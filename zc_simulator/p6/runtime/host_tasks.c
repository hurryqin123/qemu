/* Internal P6 scalar and real NPU DMA CP task firmware. */
#include <stdint.h>
#include "hw/misc/zc-p6-task.h"
#include "../p6_dispatch_abi.h"
#include "task_notify.h"

#define DISPATCH 0x7c000000ULL
#define CONTROL 0x20010000ULL
#define DDR1 0x4000000000ULL
#define TOTAL (DIE_COUNT * 6)
extern void worker_entry(void);
extern void npu_dma_cp(const uint64_t *descriptor);

static inline volatile uint32_t *word(uint64_t a) { return (volatile uint32_t *)a; }
static inline volatile uint64_t *wide(uint64_t a) { return (volatile uint64_t *)a; }
static inline void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static inline uint32_t rd(unsigned a) { return *word(DISPATCH + a); }
static inline uint64_t rd64(unsigned a) { return *wide(DISPATCH + a); }
static inline void wr(unsigned a, uint32_t v) { *word(DISPATCH + a) = v; }
static inline void wr64(unsigned a, uint64_t v) { *wide(DISPATCH + a) = v; }
static uint32_t acquire(unsigned off) {
    uint32_t v = *word(P6T_BASE + off);
    fence();
    return v;
}
static void publish(unsigned off, uint32_t v) {
    fence();
    *word(P6T_BASE + off) = v;
}

void worker_main(uint64_t slot, uint64_t mask, uint64_t source, uint64_t dest,
                 uint64_t words, uint64_t seed, uint64_t gate, uint64_t opcode) {
    uint64_t rank = 0, count = 0, id;
    __asm__ volatile("csrr %0,mhartid" : "=r"(id));
    unsigned core = slot % 6;
    uint64_t expected = ((slot / 6) << 5) | (core < 2 ? core + 1 : core + 14);
    for (unsigned i = 0; i < TOTAL; ++i) {
        if ((mask >> i) & 1) {
            ++count;
            if (i < slot) ++rank;
        }
    }
    if (slot >= TOTAL || id != expected || !count || !((mask >> slot) & 1)) {
        wr(P6D_COMPLETE, 0x1000 + slot);
        for (;;) __asm__ volatile("nop");
    }
    if (gate) {
        while (!*word(gate)) __asm__ volatile("nop");
        fence();
    }
    if (opcode == P6T_DMA_CP) {
        /* Partition contiguous 32-byte blocks; every CP owns a disjoint span. */
        uint64_t blocks = words / 8;
        uint64_t first = blocks * rank / count;
        uint64_t last = blocks * (rank + 1) / count;
        uint64_t cursor = first;
        uint32_t instructions = 0;
        while (cursor < last) {
            uint64_t n = last - cursor;
            if (n > P6T_CP_CHUNK_BYTES / 32) n = P6T_CP_CHUNK_BYTES / 32;
            uint64_t d[16] __attribute__((aligned(16)));
            for (unsigned i = 0; i < 16; ++i)
                ((volatile uint64_t *)d)[i] = 0;
            d[0] = 1ULL << 54; /* normal transport, DDR -> DDR */
            d[1] = source + cursor * 32;
            d[2] = dest + cursor * 32;
            d[4] = d[6] = 32ULL << 32;
            d[5] = d[7] = n;
            d[10] = d[11] = 1 | (32ULL << 16) | (n << 40) | (1ULL << 56);
            npu_dma_cp(d); /* Includes enhanced fence before descriptor reuse. */
            cursor += n;
            ++instructions;
            *wide(P6T_BASE + P6T_OFF_CP_SLOTS64 + slot * 8) = (cursor - first) * 32;
            fence();
        }
        uint64_t bytes = (last - first) * 32;
        *word(P6T_BASE + P6T_OFF_CP_SLOTS32 + slot * 4) =
            bytes > UINT32_MAX ? UINT32_MAX : bytes;
        *word(P6T_BASE + P6T_OFF_CP_COUNTS + slot * 4) = instructions;
        *(volatile uint16_t *)(P6T_BASE + P6T_OFF_CP_SLOTS + slot * 2) =
            bytes > UINT16_MAX ? UINT16_MAX : bytes;
    } else {
        for (uint64_t i = rank; i < words; i += count)
            *word(dest + i * 4) = *word(source + i * 4) ^ (uint32_t)seed;
    }
    fence();
    if (P6_TASK_MAILBOX && opcode == P6T_DMA_CP) task_notify_worker(slot);
    wr(P6D_COMPLETE, 0);
    for (;;) __asm__ volatile("nop");
}

void firmware_main(void) {
    if (acquire(P6T_OFF_MAGIC) != P6T_MAGIC ||
        acquire(P6T_OFF_VERSION) != P6T_VERSION ||
        acquire(P6T_OFF_CAPACITY) != TOTAL ||
        rd(P6D_BASE) != P6D_MAGIC || rd(P6D_CAPACITY) != TOTAL) {
        *word(CONTROL + 4) = 1;
        for (;;) __asm__ volatile("nop");
    }
    uint64_t max_bytes = *wide(P6T_BASE + P6T_OFF_MAX_BYTES64);
    if (!max_bytes) max_bytes = *word(P6T_BASE + P6T_OFF_MAX_BYTES);
    if (!max_bytes) max_bytes = P6T_LEGACY_MAX_BYTES; /* Older QEMU. */
    if (max_bytes > P6T_FORMAT_MAX_BYTES) max_bytes = P6T_FORMAT_MAX_BYTES;
    *word(P6T_BASE + P6T_OFF_FW_MAX_BYTES) = P6T_COMPAT_MAX_BYTES;
    *wide(P6T_BASE + P6T_OFF_FW_MAX_BYTES64) = P6T_FORMAT_MAX_BYTES;
    publish(P6T_OFF_READY, P6T_READY);
    fence();
    *word(CONTROL + 8) = 0x50365032;
    for (;;) {
        if (acquire(P6T_OFF_STATE) != P6T_SUBMITTED) continue;
        uint64_t mask = *wide(P6T_BASE + P6T_OFF_MASK);
        uint64_t source = *wide(P6T_BASE + P6T_OFF_SOURCE);
        uint64_t dest = *wide(P6T_BASE + P6T_OFF_DEST);
        uint64_t words = *word(P6T_BASE + P6T_OFF_WORDS);
        uint64_t seed = *word(P6T_BASE + P6T_OFF_SEED);
        uint64_t gate = *wide(P6T_BASE + P6T_OFF_GATE);
        uint32_t opcode = *word(P6T_BASE + P6T_OFF_OPCODE);
        uint32_t exit_code = 0;
        if (!mask || (mask >> TOTAL) || !words || words * 4 > max_bytes ||
            (opcode == P6T_XOR32 && words * 4 > P6T_LEGACY_MAX_BYTES) ||
            (opcode != P6T_XOR32 && opcode != P6T_DMA_CP) ||
            (opcode == P6T_DMA_CP &&
             ((mask & ~P6T_NPU_MASK) || seed || ((source | dest | (words * 4)) & 31)))) {
            *word(P6T_BASE + P6T_OFF_EXIT) = 0x2000;
            publish(P6T_OFF_STATE, P6T_FAILED);
            continue;
        }
        wr(P6D_ERROR, 0);
        uint64_t dispatch_mask = mask;
        if (P6_TASK_MAILBOX && opcode == P6T_DMA_CP) {
            task_notify_prepare(mask, *word(P6T_BASE + P6T_OFF_SEQUENCE));
#if P6_TASK_MAILBOX
            wr64(P6D_PC(0), (uint64_t)notify_receiver_entry);
            wr64(P6D_SP(0), DDR1 + P6T_STACK_TOP);
            wr64(P6D_ARG(0, 0), mask);
#endif
            dispatch_mask |= 1;
        }
        *wide(P6T_BASE + P6T_OFF_CP_MASK) = 0;
        for (unsigned slot = 0; slot < TOTAL; ++slot) {
            *(volatile uint16_t *)(P6T_BASE + P6T_OFF_CP_SLOTS + slot * 2) = 0;
            *word(P6T_BASE + P6T_OFF_CP_SLOTS32 + slot * 4) = 0;
            *word(P6T_BASE + P6T_OFF_CP_COUNTS + slot * 4) = 0;
            *wide(P6T_BASE + P6T_OFF_CP_SLOTS64 + slot * 8) = 0;
        }
        for (unsigned slot = 0; slot < TOTAL; ++slot) {
            if (!((mask >> slot) & 1)) continue;
            wr64(P6D_PC(slot), (uint64_t)worker_entry);
            wr64(P6D_SP(slot), DDR1 + P6T_STACK_TOP - (slot % 6) * 0x10000);
            wr64(P6D_ARG(slot, 0), slot);
            wr64(P6D_ARG(slot, 1), mask);
            wr64(P6D_ARG(slot, 2), source);
            wr64(P6D_ARG(slot, 3), dest);
            wr64(P6D_ARG(slot, 4), words);
            wr64(P6D_ARG(slot, 5), seed);
            wr64(P6D_ARG(slot, 6), gate);
            wr64(P6D_ARG(slot, 7), opcode);
        }
        wr64(P6D_SUBMIT, dispatch_mask);
        if (rd(P6D_ERROR)) {
            *word(P6T_BASE + P6T_OFF_EXIT) = 0x3000 | rd(P6D_ERROR);
            publish(P6T_OFF_STATE, P6T_FAILED);
            continue;
        }
        *wide(P6T_BASE + 0x60) = mask; // Diagnostics: actual started slots.
        publish(P6T_OFF_STATE, P6T_RUNNING);
        if (P6_TASK_MAILBOX && opcode == P6T_DMA_CP) task_notify_wait(mask);
        /* Notifications follow data completion. COMPLETE is still the authority
         * for releasing workers; drain their final instructions before ACK. */
        while ((rd64(P6D_DONE) & dispatch_mask) != dispatch_mask) __asm__ volatile("nop");
        for (unsigned slot = 0; slot < TOTAL; ++slot)
            if ((mask >> slot) & 1) {
                uint32_t code = rd(P6D_EXIT(slot));
                if (!exit_code && code) exit_code = code;
            }
        if (dispatch_mask != mask && !exit_code) exit_code = rd(P6D_EXIT(0));
        if (P6_TASK_MAILBOX && opcode == P6T_DMA_CP && !exit_code)
            exit_code = *word(P6N_BASE + P6N_ERROR);
        wr64(P6D_ACK, dispatch_mask);
        if (P6_TASK_MAILBOX && opcode == P6T_DMA_CP)
            *wide(P6N_BASE + P6N_RECLAIMED) =
                rd64(P6D_BUSY) | rd64(P6D_DONE) ? 0 : dispatch_mask;
        uint64_t cp_mask = 0;
        for (unsigned slot = 0; slot < TOTAL; ++slot)
            if (*wide(P6T_BASE + P6T_OFF_CP_SLOTS64 + slot * 8))
                cp_mask |= 1ULL << slot;
        *wide(P6T_BASE + P6T_OFF_CP_MASK) = cp_mask;
        if (!exit_code && rd(P6D_ERROR)) exit_code = 0x4000 | rd(P6D_ERROR);
        *wide(P6T_BASE + 0x68) = mask; // Diagnostics: consumed core completions.
        *word(P6T_BASE + P6T_OFF_EXIT) = exit_code;
        publish(P6T_OFF_STATE, exit_code ? P6T_FAILED : P6T_DONE);
    }
}
