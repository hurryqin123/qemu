/* Standalone MCU/NPU flat images; no host_tasks.c or task queue dependency. */
#include "abi.h"
#include "../p6_dispatch_abi.h"
extern void image_irq_entry(void), npu_dma_cp(const uint64_t *);
static void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static uint64_t hart(void) {
    uint64_t h; __asm__ volatile("csrr %0,mhartid" : "=r"(h)); return h;
}
void image_irq(void) {
    volatile struct image_record *r = (void *)IMAGE_RECORD;
    uint64_t cause;
    __asm__ volatile("csrr %0,mcause" : "=r"(cause));
    r->cause = cause;
    r->sender = *(volatile uint32_t *)(IMAGE_MBOX + 12);
    uint32_t seq = *(volatile uint32_t *)(IMAGE_MBOX + 8);
    if (!(cause >> 63) || (cause & 0x3ff) != 144 ||
        !(*(volatile uint32_t *)IMAGE_MBOX & 1)) r->error = 1;
    *(volatile uint32_t *)IMAGE_MBOX = 1;
    fence();
    r->sequence = seq;
}
void image_main(uint64_t sequence) {
    volatile struct image_record *r = (void *)(IMAGE_RECORD + (IMAGE_IS_MCU ? 0 : 0x100));
    r->hart = hart();
    r->build = IMAGE_BUILD_ID;
#if IMAGE_IS_MCU
    *(volatile uint32_t *)IMAGE_MBOX = 255;
    *(volatile uint32_t *)(IMAGE_MBOX + 4) = 1;
    __asm__ volatile("csrw mtvec,%0" :: "r"(image_irq_entry));
    volatile uint8_t *ctrl = (void *)(0x20000ULL + 0x1000 + 144 * 4);
    ctrl[1] = 1; ctrl[2] = 0; ctrl[3] = 0x80;
    __asm__ volatile("csrs mie,%0; csrs mstatus,%1" :: "r"(0x800UL), "r"(8UL));
    fence(); r->ready = sequence;
    while (r->sequence != sequence) __asm__ volatile("wfi");
    __asm__ volatile("csrci mstatus,8");
    *(volatile uint32_t *)(IMAGE_MBOX + 4) = 0;
#else
    volatile struct image_config *cfg = (void *)IMAGE_CONFIG;
    uint64_t d[16] __attribute__((aligned(16)));
    for (unsigned i = 0; i < 16; ++i) ((volatile uint64_t *)d)[i] = 0;
    /* This sample issues one CP instruction; its 544-byte test is not a model limit. */
    uint64_t blocks = cfg->bytes / 32;
    d[0] = 1ULL << 54;
    d[1] = cfg->source; d[2] = cfg->destination;
    d[4] = d[6] = 32ULL << 32;
    d[5] = d[7] = blocks;
    d[10] = d[11] = 1 | (32ULL << 16) | (blocks << 40) | (1ULL << 56);
    r->ready = sequence;
    npu_dma_cp(d);
    *(volatile uint32_t *)(cfg->notify + 8) = sequence;
    *(volatile uint32_t *)(cfg->notify + 12) = hart();
    fence();
    *(volatile uint32_t *)(cfg->notify + 16) = 1;
    fence(); r->sequence = sequence;
#endif
    fence();
    *(volatile uint32_t *)(0x7c000000ULL + P6D_COMPLETE) = 0;
    for (;;) __asm__ volatile("nop");
}
