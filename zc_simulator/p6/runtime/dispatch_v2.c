/* Local P6 experiment: real task dispatch, completion and repeated dispatch. */
#include <stdint.h>
#include "../p6_dispatch_abi.h"

#define TOTAL (DIE_COUNT * 6)
#define DISPATCH 0x7c000000ULL
#define CONTROL 0x20010000ULL
#define DDR1 0x4000000000ULL
#define SEED 0x200000ULL
#define MATRIX 0x240000ULL
extern void worker_entry(void);
extern volatile uint64_t tohost;

static inline volatile uint32_t *word(uint64_t a) { return (volatile uint32_t *)a; }
static inline volatile uint64_t *wide(uint64_t a) { return (volatile uint64_t *)a; }
static inline uint32_t rd(unsigned a) { return *word(DISPATCH + a); }
static inline uint64_t rd64(unsigned a) { return *wide(DISPATCH + a); }
static inline void wr(unsigned a, uint32_t v) { *word(DISPATCH + a) = v; }
static inline void wr64(unsigned a, uint64_t v) { *wide(DISPATCH + a) = v; }
static inline void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static inline uint64_t global(unsigned die, uint64_t off) {
    return ((uint64_t)die << 40) | (1ULL << 39) | DDR1 | off;
}
static void require(int cond, unsigned code) {
    if (!cond) {
        *word(CONTROL + 4) = code;
        fence();
        for (;;) __asm__ volatile("nop");
    }
}
static void error(unsigned expected, unsigned code) {
    require(rd(P6D_ERROR) == expected, code);
    wr(P6D_ERROR, 0);
    require(rd(P6D_ERROR) == 0, code + 1);
}
static void rejected_load(unsigned offset, unsigned code) {
    uint64_t count = *word(CONTROL + 68);
    *word(CONTROL + 64) = 0;
    __asm__ volatile(".option push\n.option norvc\nld zero,0(%0)\n.option pop"
                     :: "r"(DISPATCH + offset) : "t0", "t1", "memory");
    require(*word(CONTROL + 64) == 5 && *word(CONTROL + 68) == count + 1, code);
}
static uint64_t hart(unsigned slot) {
    unsigned core = slot % 6;
    return ((uint64_t)(slot / 6) << 5) | (core < 2 ? core + 1 : core + 14);
}
static uint32_t payload(unsigned round, unsigned slot, unsigned target) {
    return 0xd6000000U | (round << 16) | (slot << 8) | target;
}

void worker_main(uint64_t slot, uint64_t round, uint64_t expected_hart,
                 uint64_t a3, uint64_t a4, uint64_t a5, uint64_t a6, uint64_t a7) {
    uint64_t actual, sp;
    __asm__ volatile("csrr %0,mhartid" : "=r"(actual));
    __asm__ volatile("mv %0,sp" : "=r"(sp));
    uint64_t top = DDR1 + 0x1000000 - (slot % 6) * 0x10000;
    require(slot < TOTAL && actual == expected_hart && actual == hart(slot), 0x1000 + slot);
    require(sp <= top && sp > top - 0x10000 && !(sp & 15), 0x2000 + slot);
    require(a3 == 0xabc003 && a4 == 0xabc004 && a5 == 0xabc005 &&
            a6 == 0xabc006 && a7 == 0xabc007, 0x3000 + slot);
    if (!slot && round == 1) {
        wr64(P6D_PC(TOTAL - 1), 0); // Actual worker cannot configure another slot.
        fence();
        *word(CONTROL + 60) = 1;
    }
    while (*word(CONTROL + 24) != round) __asm__ volatile("nop");
    fence();
    require(*word(DDR1 + SEED) == (0x52000000U | (round << 8) | (slot / 6)),
            0x4000 + slot);
    for (unsigned target = 0; target < DIE_COUNT; ++target) {
        require(*word(global(target, SEED)) == (0x52000000U | (round << 8) | target),
                0x5000 + slot);
        *word(global(target, MATRIX + round * 0x1000 + slot * 4)) =
            payload(round, slot, target);
    }
    fence();
    // The last slot deliberately returns nonzero, including slot 47 on 8 die.
    wr(P6D_COMPLETE, slot == TOTAL - 1 ? (0x6000U | round) : 0);
    require(0, 0x7000 + slot); // Completion must suspend this actual processor.
}

static void configure(unsigned slot, unsigned round) {
    wr64(P6D_PC(slot), (uint64_t)worker_entry);
    wr64(P6D_SP(slot), DDR1 + 0x1000000 - (slot % 6) * 0x10000);
    wr64(P6D_ARG(slot, 0), slot);
    wr64(P6D_ARG(slot, 1), round);
    wr64(P6D_ARG(slot, 2), hart(slot));
    for (unsigned arg = 3; arg < 8; ++arg)
        wr64(P6D_ARG(slot, arg), 0xabc000U + arg);
}

void firmware_main(void) {
    uint64_t all = (1ULL << TOTAL) - 1;
    require(rd(P6D_BASE) == P6D_MAGIC && rd(P6D_BASE + 4) == P6D_VERSION &&
            rd(P6D_CAPACITY) == TOTAL, 0x10);
    require(!rd64(P6D_BUSY) && !rd64(P6D_DONE), 0x11);
    rejected_load(8, 0x12); // Legacy registers are unavailable in explicit v2 mode.
    rejected_load(P6D_BASE, 0x13); // 64-bit access to a 32-bit register.
    rejected_load(P6D_SLOT(TOTAL), 0x14); // Capacity boundary.
    rejected_load(P6D_SLOT(0) + 0x60, 0x15); // Reserved slot register.
    wr64(P6D_SUBMIT, 0); error(P6D_ERR_MASK, 0x20);
    wr64(P6D_SUBMIT, 1ULL << TOTAL); error(P6D_ERR_MASK, 0x22);
    wr(P6D_SUBMIT, 1); error(P6D_ERR_ACCESS, 0x24);
    *(volatile uint8_t *)(DISPATCH + P6D_SUBMIT) = 1;
    error(P6D_ERR_ACCESS, 0x30);
    wr64(P6D_COMPLETE, 0); error(P6D_ERR_ACCESS, 0x32);
    wr64(P6D_PC(TOTAL), 1); error(P6D_ERR_ACCESS, 0x26);
    wr(P6D_COMPLETE, 0); error(P6D_ERR_CALLER, 0x28);
    wr64(P6D_ACK, 1); error(P6D_ERR_TASK, 0x2a);
    // A bad final descriptor must reject the entire batch, including slot zero.
    for (unsigned slot = 0; slot < TOTAL; ++slot) configure(slot, 1);
    wr64(P6D_SP(TOTAL - 1), 3);
    wr64(P6D_SUBMIT, all); error(P6D_ERR_TASK, 0x2c);
    require(!rd64(P6D_BUSY) && rd(P6D_GENERATION(0)) == 0, 0x2e);
    *word(CONTROL + 8) = 0x50365032;
    fence();
    for (unsigned round = 1; round <= 3; ++round) {
        // Third round exercises sparse selection across the 32-bit boundary.
        uint64_t mask = round < 3 ? all : ((1ULL << (TOTAL - 1)) | 1);
        if (TOTAL > 32 && round == 3) mask |= (1ULL << 31) | (1ULL << 32);
        while (*word(CONTROL) != round) __asm__ volatile("nop");
        for (unsigned slot = 0; slot < TOTAL; ++slot) {
            require(rd64(P6D_HART(slot)) == hart(slot), 0x100 + slot);
            if ((mask >> slot) & 1) configure(slot, round);
        }
        wr64(P6D_SUBMIT, mask);
        require(rd64(P6D_BUSY) == mask, 0x200 + round);
        wr64(P6D_SUBMIT, mask); error(P6D_ERR_BUSY, 0x210 + round * 2);
        wr64(P6D_PC(TOTAL - 1), 0); error(P6D_ERR_BUSY, 0x220 + round * 2);
        require(rd64(P6D_PC(TOTAL - 1)) == (uint64_t)worker_entry, 0x230 + round);
        if (round == 1) {
            while (!*word(CONTROL + 60)) __asm__ volatile("nop");
            error(P6D_ERR_CALLER, 0x240);
        }
        *wide(CONTROL + 32) = rd64(P6D_BUSY);
        *word(CONTROL + 16) = round * 10 + 2;
        fence();
        while (rd64(P6D_DONE) != mask) __asm__ volatile("nop");
        require(rd64(P6D_BUSY) == 0, 0x250 + round);
        for (unsigned slot = 0; slot < TOTAL; ++slot) {
            unsigned expected_generation = round < 3 || ((mask >> slot) & 1) ? round : 2;
            require(rd(P6D_GENERATION(slot)) == expected_generation, 0x300 + slot);
            require(rd(P6D_EXIT(slot)) == (slot == TOTAL - 1 ? (0x6000U | round) : 0),
                    0x400 + slot);
            *word(CONTROL + 0x100 + slot * 8) = rd(P6D_EXIT(slot));
            *word(CONTROL + 0x104 + slot * 8) = rd(P6D_GENERATION(slot));
        }
        wr64(P6D_SUBMIT, mask); error(P6D_ERR_UNACKED, 0x500 + round * 2);
        wr64(P6D_PC(TOTAL - 1), 0); error(P6D_ERR_UNACKED, 0x510 + round * 2);
        *wide(CONTROL + 40) = rd64(P6D_DONE);
        wr64(P6D_ACK, mask);
        require(rd64(P6D_DONE) == 0 && rd(P6D_ERROR) == 0, 0x520 + round);
        fence();
        *word(CONTROL + 16) = round * 10 + 3;
    }
    *word(CONTROL + 12) = 1;
    fence();
    tohost = 1;
    for (;;) __asm__ volatile("nop");
}
