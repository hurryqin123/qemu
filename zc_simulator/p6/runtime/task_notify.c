/* Internal P6 experiment: MCU0 receives real CP completion doorbells. */
#include "task_notify.h"
#include "../p6_dispatch_abi.h"
#if P6_TASK_MAILBOX
#define MB 0x18019000ULL
#define TOTAL (DIE_COUNT * 6)
extern void notify_irq_entry(void);
static inline volatile uint32_t *word(uint64_t a) { return (volatile uint32_t *)a; }
static inline volatile uint64_t *wide(uint64_t a) { return (volatile uint64_t *)a; }
static inline void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static inline uint64_t hart(void) {
    uint64_t id; __asm__ volatile("csrr %0,mhartid" : "=r"(id)); return id;
}

void task_notify_prepare(uint64_t mask, uint32_t sequence) {
    /* Dispatcher has no outstanding workers when the next task is installed. */
    for (unsigned off = 0; off < P6N_SIZE; off += 4) *word(P6N_BASE + off) = 0;
    *word(P6N_BASE) = P6N_MAGIC;
    *word(P6N_BASE + P6N_SEQUENCE) = sequence;
    *wide(P6N_BASE + P6N_EXPECTED) = mask;
    *wide(P6N_BASE + P6N_DISPATCHED) = mask | 1;
    *word(MB + 4) = 0;
    *word(MB) = 255;
    fence();
}

void task_notify_worker(unsigned slot) {
    while (!*word(P6N_BASE + P6N_READY)) __asm__ volatile("nop");
    fence();
    /* One writer per slot. DATA registers are only doorbells, never a queue. */
    *word(P6N_BASE + P6N_HARTS + slot * 4) = hart();
    *word(P6N_BASE + P6N_FLAGS + slot * 4) = *word(P6N_BASE + P6N_SEQUENCE);
    fence();
    uint64_t channel = slot / 6;
    uint64_t target = (1ULL << 39) | MB; /* SYSID0, chip0/die0/MCU0. */
    *word(target + 8 + channel * 12) = slot;
    *word(target + 12 + channel * 12) = *word(P6N_BASE + P6N_SEQUENCE);
    fence();
    *word(target + 16 + channel * 12) = 1;
}

void notify_irq_main(void) {
    uint64_t cause;
    __asm__ volatile("csrr %0,mcause" : "=r"(cause));
    unsigned irq = cause & 0x3ff;
    if (!(cause >> 63) || irq < 137 || irq > 144) {
        *word(P6N_BASE + P6N_ERROR) = 1;
        return;
    }
    unsigned channel = 144 - irq;
    /* Clear before scanning: a concurrent later doorbell remains pending. */
    *word(MB) = 1U << channel;
    fence();
    ++*word(P6N_BASE + P6N_IRQS);
    *word(P6N_BASE + P6N_CHANNELS) |= 1U << channel;
    uint64_t mask = *wide(P6N_BASE + P6N_EXPECTED);
    uint64_t received = *wide(P6N_BASE + P6N_RECEIVED);
    uint32_t sequence = *word(P6N_BASE + P6N_SEQUENCE);
    for (unsigned slot = 0; slot < TOTAL; ++slot) {
        if (!((mask >> slot) & 1) ||
            *word(P6N_BASE + P6N_FLAGS + slot * 4) != sequence) continue;
        unsigned expected = ((slot / 6) << 5) | (slot % 6 + 14);
        if (*word(P6N_BASE + P6N_HARTS + slot * 4) != expected) {
            *word(P6N_BASE + P6N_ERROR) = 2;
            continue;
        }
        received |= 1ULL << slot;
    }
    fence();
    *wide(P6N_BASE + P6N_RECEIVED) = received;
}

void notify_receiver_main(uint64_t mask) {
    *word(P6N_BASE + P6N_HART) = hart();
    __asm__ volatile("csrw mtvec,%0" :: "r"((uint64_t)notify_irq_entry));
    for (unsigned ch = 0; ch < DIE_COUNT; ++ch) {
        volatile uint8_t *ctrl = (volatile uint8_t *)(0x21000ULL + (144 - ch) * 4);
        ctrl[1] = 1; ctrl[2] = 0; ctrl[3] = 0x80;
    }
    *word(MB + 4) = (1U << DIE_COUNT) - 1;
    __asm__ volatile("csrs mie,%0; csrs mstatus,%1" :: "r"(0x800UL), "r"(8UL));
    fence();
    *word(P6N_BASE + P6N_READY) = 1;
    for (;;) {
        /* Avoid check/interrupt/WFI races. A pending IRQ wakes WFI with MIE=0. */
        __asm__ volatile("csrci mstatus,8" ::: "memory");
#if P6_NOTIFY_TEST_HOOKS
        if (*word(P6N_BASE + P6N_TEST_HOLD)) continue;
#endif
        if (*wide(P6N_BASE + P6N_RECEIVED) == mask) break;
        __asm__ volatile("wfi" ::: "memory");
#if P6_NOTIFY_TEST_HOOKS
        if (*word(P6N_BASE + P6N_TEST_HOLD)) continue;
#endif
        __asm__ volatile("csrsi mstatus,8" ::: "memory");
    }
    *word(MB + 4) = 0;
    *word(MB) = 255;
    fence();
    *word(0x7c000000ULL + P6D_COMPLETE) = 0;
    for (;;) __asm__ volatile("nop");
}

void task_notify_wait(uint64_t mask) {
    /* core0 bridges Host requests; MCU0 is the hardware IRQ recipient. */
    while (*wide(P6N_BASE + P6N_RECEIVED) != mask) __asm__ volatile("nop");
    fence();
}
#endif
