/* Local P6 integration probe: real per-die ECLIC interrupts and CP notification. */
#include <stdint.h>
#include "../p6_dispatch_abi.h"
#define TOTAL (DIE_COUNT * 6)
#define MB 0x18019000ULL
#define DDR 0x4000000000ULL
#define CONTROL 0x20010000ULL
#define RECORD 0x300000ULL
#define SOURCE 0x600000ULL
#define DEST 0x610000ULL
#define WORDS 136
extern void worker_entry(void), irq_entry(void), manager_trap(void);
extern void npu_dma_cp(const uint64_t *d);
extern void bad_load(uint64_t), bad_store(uint64_t), bad_wide(uint64_t), bad_byte(uint64_t);
extern volatile uint64_t tohost;
struct record {
    uint32_t ready, count, hart, error;
    uint64_t cause;
    uint32_t stops, local_ok;
    uint32_t channels[8], data0[8], data1[8];
};
static inline volatile uint32_t *word(uint64_t a) { return (volatile uint32_t *)a; }
static inline volatile uint64_t *wide(uint64_t a) { return (volatile uint64_t *)a; }
static inline void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static inline uint64_t global(unsigned die, uint64_t local) {
    return ((uint64_t)die << 40) | (1ULL << 39) | local;
}
static inline uint64_t hart(void) {
    uint64_t v; __asm__ volatile("csrr %0,mhartid" : "=r"(v)); return v;
}
static unsigned bank_for(unsigned h) { h &= 31; return h < 16 ? h - 1 : h - 14; }
static unsigned core_for(unsigned bank) { return bank < 2 ? bank + 1 : bank + 14; }
static volatile struct record *record(unsigned die, unsigned bank) {
    return (volatile struct record *)global(die, DDR + RECORD + bank * 0x100);
}
static uint64_t mbox(unsigned die, unsigned bank) { return global(die, MB + bank * 0x68); }
static uint32_t identity(unsigned die, unsigned bank, unsigned ch) {
    return 0x56000000 | (die << 16) | (bank << 8) | ch;
}
static void fail(unsigned code) {
    *word(CONTROL + 4) = code;
    fence();
    for (;;) __asm__ volatile("nop");
}
static void require(int ok, unsigned code) {
    if (!ok) fail(code);
    ++*word(CONTROL + 0x20);
}
static void stage(unsigned s) { fence(); *word(CONTROL + 0x10) = s; }
static void send(unsigned die, unsigned bank, unsigned ch, uint32_t value, uint32_t tag) {
    uint64_t base = mbox(die, bank) + ch * 12;
    *word(base + 8) = value;
    *word(base + 12) = tag;
    fence();
    *word(base + 16) = 1;
}
static void wait_count(unsigned die, unsigned bank, unsigned count) {
    while (record(die, bank)->count != count) {
        if (*word(CONTROL + 4)) fail(*word(CONTROL + 4));
    }
    fence();
}

void irq_main(void) {
    unsigned id = hart(), die = id >> 5, bank = bank_for(id);
    volatile struct record *r = (volatile struct record *)(DDR + RECORD + bank * 0x100);
    uint64_t cause;
    __asm__ volatile("csrr %0,mcause" : "=r"(cause));
    unsigned irq = cause & 0x3ff, base_irq = bank < 2 ? 137 : 19;
    if (!(cause >> 63) || irq < base_irq || irq > base_irq + 7) {
        r->error = 1; fail(0xe100 + die * 6 + bank);
    }
    unsigned ch = base_irq + 7 - irq;
    uint64_t base = MB + bank * 0x68;
    uint32_t value = *word(base + 8 + ch * 12);
    uint32_t tag = *word(base + 12 + ch * 12);
    if (!(*word(base) & (1U << ch))) { r->error = 2; fail(0xe200 + die * 6 + bank); }
    *word(base) = 1U << ch; /* W1C deasserts this die/core/channel only. */
    fence();
    r->hart = id;
    r->cause = cause;
    r->data0[ch] = value;
    r->data1[ch] = tag;
    ++r->channels[ch];
    unsigned mode = tag >> 28, peer = tag & 15;
    if (mode == 1 || mode == 4) {
        if (mode == 4) {
            if (bank != 2) fail(0xe300);
            uint64_t d[16] __attribute__((aligned(16)));
            for (unsigned i = 0; i < 16; ++i)
                ((volatile uint64_t *)d)[i] = 0;
            d[0] = 1ULL << 54;
            d[1] = global(die, DDR + SOURCE);
            d[2] = global(peer, DDR + DEST);
            d[4] = d[6] = 32ULL << 32;
            d[5] = d[7] = WORDS / 8;
            d[10] = d[11] = 1 | (32ULL << 16) | ((uint64_t)(WORDS / 8) << 40) | (1ULL << 56);
            npu_dma_cp(d);
        }
        send(peer, bank, 1, value, ((mode == 4 ? 5U : 2U) << 28) | die);
    } else if (mode == 2 || mode == 5) {
        if (mode == 5) {
            for (unsigned i = 0; i < WORDS; ++i)
                if (*word(DDR + DEST + i * 4) != (value ^ i)) fail(0xe400 + die);
        }
        send(peer, bank, 2, value, (3U << 28) | die);
    } else if (mode == 15) {
        r->stops = 1;
    }
    fence();
    ++r->count;
}

void worker_main(uint64_t slot) {
    unsigned die = slot / 6, bank = slot % 6;
    volatile struct record *r = (volatile struct record *)(DDR + RECORD + bank * 0x100);
    uint64_t base = MB + bank * 0x68;
    if (hart() != ((die << 5) | core_for(bank))) fail(0xd100 + slot);
    for (unsigned ch = 0; ch < 8; ++ch)
        if (*word(base + 8 + ch * 12) != identity(die, bank, ch) ||
            *word(base + 12 + ch * 12) != ~identity(die, bank, ch)) fail(0xd200 + slot);
    *word(base + 8) = identity(die, bank, 0) ^ 0x1234;
    r->local_ok = 1;
    uint64_t vector = (uint64_t)irq_entry;
    __asm__ volatile("csrw mtvec,%0" :: "r"(vector));
    uint64_t eclic = bank < 2 ? 0x20000ULL : 0x9020000ULL;
    for (unsigned ch = 0; ch < 8; ++ch) {
        unsigned irq = (bank < 2 ? 137 : 19) + 7 - ch;
        volatile uint8_t *ctrl = (volatile uint8_t *)(eclic + 0x1000 + irq * 4);
        ctrl[1] = 1; ctrl[2] = 0; ctrl[3] = 0x80;
    }
    __asm__ volatile("csrs mie,%0; csrs mstatus,%1" :: "r"(0x800UL), "r"(8UL));
    fence(); r->ready = 1;
    while (!r->stops) __asm__ volatile("wfi");
    fence();
    *word(0x7c000000ULL + P6D_COMPLETE) = 0;
    for (;;) __asm__ volatile("nop");
}

void firmware_main(void) {
    stage(1);
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank) {
            uint64_t base = mbox(die, bank);
            require(*word(base) == 0 && *word(base + 4) == 0, 0x100);
            for (unsigned ch = 0; ch < 8; ++ch) {
                *word(base + 8 + ch * 12) = identity(die, bank, ch);
                *word(base + 12 + ch * 12) = ~identity(die, bank, ch);
            }
        }
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank)
            for (unsigned ch = 0; ch < 8; ++ch)
                require(*word(mbox(die, bank) + 8 + ch * 12) == identity(die, bank, ch), 0x101);
    unsigned fault_count = *word(CONTROL + 0x44);
    const uint64_t invalid[] = {
        (1ULL << 40) | MB, (1ULL << 44) | global(0, MB),
        global(DIE_COUNT, MB), (1ULL << 46) | global(0, MB), global(0, MB + 0x400)
    };
    for (unsigned i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
        bad_load(invalid[i]);
        require(*word(CONTROL + 0x40) == 5 && *word(CONTROL + 0x44) == ++fault_count, 0x110 + i);
        bad_store(invalid[i]);
        require(*word(CONTROL + 0x40) == 7 && *word(CONTROL + 0x44) == ++fault_count, 0x120 + i);
    }
    bad_wide(global(0, MB));
    require(*word(CONTROL + 0x40) == 7 && *word(CONTROL + 0x44) == ++fault_count, 0x130);
    bad_byte(global(0, MB));
    require(*word(CONTROL + 0x40) == 7 && *word(CONTROL + 0x44) == ++fault_count, 0x131);
    require(*word(mbox(0, 0)) == 0 && *word(mbox(0, 0) + 8) == identity(0, 0, 0), 0x132);
    stage(2);
    const uint64_t all = (1ULL << TOTAL) - 1;
    for (unsigned slot = 0; slot < TOTAL; ++slot) {
        *wide(0x7c000000ULL + P6D_PC(slot)) = (uint64_t)worker_entry;
        *wide(0x7c000000ULL + P6D_SP(slot)) = DDR + 0x1000000 - (slot % 6) * 0x10000;
        *wide(0x7c000000ULL + P6D_ARG(slot, 0)) = slot;
    }
    *wide(0x7c000000ULL + P6D_SUBMIT) = all;
    require(*word(0x7c000000ULL + P6D_ERROR) == 0, 0x200);
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank) {
            while (!record(die, bank)->ready) if (*word(CONTROL + 4)) fail(*word(CONTROL + 4));
            require(record(die, bank)->local_ok &&
                    *word(mbox(die, bank) + 8) == (identity(die, bank, 0) ^ 0x1234), 0x201);
        }
    stage(3);
    /* Identical bank/channel on every die, pending while INTEN is clear. */
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank) {
            for (unsigned ch = 0; ch < 8; ++ch)
                send(die, bank, ch, identity(die, bank, ch), 0);
            require(*word(mbox(die, bank)) == 255 && record(die, bank)->count == 0, 0x300);
        }
    /* W1C on one die cannot clear pending on another. */
    *word(mbox(0, 2)) = 128;
    require(*word(mbox(0, 2)) == 127 && *word(mbox(DIE_COUNT - 1, 2)) == 255, 0x301);
    send(0, 2, 7, identity(0, 2, 7), 0);
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank) *word(mbox(die, bank) + 4) = 255;
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank) {
            volatile struct record *r = record(die, bank);
            wait_count(die, bank, 8);
            require(r->hart == ((die << 5) | core_for(bank)) && !r->error &&
                    *word(mbox(die, bank)) == 0, 0x302);
            for (unsigned ch = 0; ch < 8; ++ch)
                require(r->channels[ch] == 1 && r->data0[ch] == identity(die, bank, ch), 0x303);
        }
    stage(4);
    unsigned pairs = 0;
    for (unsigned source = 0; source < DIE_COUNT; ++source)
        for (unsigned target = 0; target < DIE_COUNT; ++target) {
            if (source == target) continue;
            ++pairs;
            for (unsigned bank = 0; bank < 6; ++bank) {
                unsigned sc = record(source, bank)->count, tc = record(target, bank)->count;
                uint32_t token = 0x65000000 | (source << 16) | (target << 8) | bank;
                send(source, bank, 0, token, (1U << 28) | target);
                wait_count(target, bank, tc + 1);
                wait_count(source, bank, sc + 2);
                require(record(target, bank)->data0[1] == token &&
                        record(source, bank)->data0[2] == token &&
                        record(target, bank)->data1[1] == ((2U << 28) | source) &&
                        record(source, bank)->data1[2] == ((3U << 28) | target), 0x400);
            }
        }
    *word(CONTROL + 0x24) = pairs;
    stage(5);
    for (unsigned source = 0; source < DIE_COUNT; ++source)
        for (unsigned target = 0; target < DIE_COUNT; ++target) {
            if (source == target) continue;
            unsigned sc = record(source, 2)->count, tc = record(target, 2)->count;
            uint32_t token = 0x67000000 | (source << 8) | target;
            for (unsigned i = 0; i < WORDS; ++i) {
                *word(global(source, DDR + SOURCE + i * 4)) = token ^ i;
                *word(global(target, DDR + DEST + i * 4)) = 0xdeadbeef;
            }
            fence();
            send(source, 2, 0, token, (4U << 28) | target);
            wait_count(target, 2, tc + 1);
            wait_count(source, 2, sc + 2);
            require(record(target, 2)->data0[1] == token && record(source, 2)->data0[2] == token, 0x500);
            for (unsigned i = 0; i < WORDS; ++i)
                require(*word(global(target, DDR + DEST + i * 4)) == (token ^ i), 0x501);
        }
    *word(CONTROL + 0x28) = pairs;
    stage(6);
    for (unsigned die = 0; die < DIE_COUNT; ++die)
        for (unsigned bank = 0; bank < 6; ++bank) send(die, bank, 7, 0, 15U << 28);
    while (*wide(0x7c000000ULL + P6D_DONE) != all) __asm__ volatile("nop");
    for (unsigned slot = 0; slot < TOTAL; ++slot)
        require(*word(0x7c000000ULL + P6D_EXIT(slot)) == 0, 0x600 + slot);
    *wide(0x7c000000ULL + P6D_ACK) = all;
    require(*wide(0x7c000000ULL + P6D_DONE) == 0, 0x601);
    fence(); *word(CONTROL + 12) = 1;
    tohost = 1;
    for (;;) __asm__ volatile("nop");
}
