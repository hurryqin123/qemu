/* Internal functional probe: two MCU + four NPU harts per die, two rounds. */
#include <stdint.h>

#ifndef DIE_COUNT
#error DIE_COUNT must be 4 or 8
#endif
#define DDR1 0x4000000000ULL
#define SEED 0x200000ULL
#define MATRIX 0x210000ULL
#define STATUS 0x220000ULL
#define CONTROL 0x20010000ULL
#define DISPATCH 0x7c000000ULL
#define TOTAL (DIE_COUNT * 6)

extern void worker_entry(void);
extern volatile uint64_t tohost;

static inline void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static inline uint64_t hartid(void) {
    uint64_t id;
    __asm__ volatile("csrr %0,mhartid" : "=r"(id));
    return id;
}
static inline volatile uint32_t *word(uint64_t addr) {
    return (volatile uint32_t *)addr;
}
static inline uint64_t global(unsigned die, uint64_t offset) {
    return ((uint64_t)die << 40) | (1ULL << 39) | DDR1 | offset;
}
static uint32_t payload(unsigned round, unsigned source, unsigned target) {
    return 0xa6000000U | (round << 16) | (source << 8) | target;
}
static void fail(unsigned code) {
    *word(CONTROL + 4) = code;
    fence();
    for (;;) __asm__ volatile("nop");
}

void worker_main(void) {
    unsigned id = hartid();
    unsigned die = id >> 5;
    unsigned core = id & 31;
    unsigned local_slot = core < 16 ? core - 1 : core - 14;
    unsigned source = die * 6 + local_slot;
    *word(DDR1 + STATUS + local_slot * 4) = 1;
    fence();
    for (unsigned round = 1; round <= 2; ++round) {
        while (*word(CONTROL) < round) __asm__ volatile("nop");
        fence();
        if (*word(DDR1 + SEED) != (0x51000000U | (round << 8) | die))
            fail(0x10000U | source);
        for (unsigned target = 0; target < DIE_COUNT; ++target) {
            if (*word(global(target, SEED)) != (0x51000000U | (round << 8) | target))
                fail(0x20000U | (source << 8) | target);
            *word(global(target, MATRIX + source * 4)) = payload(round, source, target);
        }
        fence();
        *word(DDR1 + STATUS + local_slot * 4) = round * 2;
        fence();
        for (unsigned other = 0; other < TOTAL; ++other)
            while (*word(global(other / 6, STATUS + (other % 6) * 4)) < round * 2)
                __asm__ volatile("nop");
        fence();
        for (unsigned other = 0; other < TOTAL; ++other)
            if (*word(DDR1 + MATRIX + other * 4) != payload(round, other, die))
                fail(0x30000U | (source << 8) | other);
        fence();
        *word(DDR1 + STATUS + local_slot * 4) = round * 2 + 1;
        fence();
    }
}

void firmware_main(void) {
    *word(CONTROL + 8) = 0x50365032U;
    *(volatile uint64_t *)(DISPATCH + 0xfff0) = 1;
    *(volatile uint64_t *)(DISPATCH + 0xa0) = (uint64_t)worker_entry;
    *(volatile uint64_t *)DISPATCH = 1;
    for (unsigned other = 0; other < TOTAL; ++other)
        while (*word(global(other / 6, STATUS + (other % 6) * 4)) < 5)
            __asm__ volatile("nop");
    fence();
    *word(CONTROL + 12) = 1;
    fence();
    tohost = 1;
    for (;;) __asm__ volatile("nop");
}
