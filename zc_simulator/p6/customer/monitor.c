/* Internal software loader example, independent of the Host CP demo queue. */
#include "abi.h"
#include "../p6_dispatch_abi.h"
static volatile uint64_t *reg(unsigned offset) {
    return (volatile uint64_t *)(0x7c000000ULL + offset);
}
static void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
extern volatile uint64_t tohost;
void monitor_main(void) {
    volatile struct image_command *c = (void *)IMAGE_COMMAND;
    unsigned count = *(volatile uint32_t *)IMAGE_BOOT_COUNT;
    uint64_t boot_mask = 0, finished = 0;
    unsigned boot_error = 0;
    for (unsigned i = 0; i < count; ++i) {
        volatile struct image_command *b = (void *)(IMAGE_BOOT_TABLE + i * sizeof(*b));
        unsigned slot = b->slot;
        *reg(P6D_PC(slot)) = b->pc;
        *reg(P6D_SP(slot)) = b->sp;
        *reg(P6D_ARG(slot, 0)) = b->argument;
        boot_mask |= 1ULL << slot;
    }
    if (boot_mask) *reg(P6D_SUBMIT) = boot_mask;
    *(volatile uint32_t *)IMAGE_CONTROL = IMAGE_READY;
    fence();
    uint64_t previous = 0;
    for (;;) {
        uint64_t done = *reg(P6D_DONE);
        if (done) {
            for (unsigned i = 0; i < 48; ++i)
                if ((done & boot_mask) & (1ULL << i))
                    boot_error |= *(volatile uint32_t *)reg(P6D_EXIT(i));
            finished |= done;
            *reg(P6D_ACK) = done;
        }
        if (boot_mask && finished == boot_mask) {
            fence();
            tohost = ((uint64_t)boot_error << 1) | 1;
            for (;;) __asm__ volatile("nop");
        }
        uint64_t seq = c->sequence;
        if (!seq || seq == previous) continue;
        fence();
        uint64_t slot = c->slot, pc = c->pc, sp = c->sp;
        unsigned capacity = *(volatile uint32_t *)reg(P6D_CAPACITY);
        uint64_t error = 0;
        if (slot >= capacity || pc < IMAGE_DDR || pc >= IMAGE_DDR + (1ULL << 38) ||
            sp <= IMAGE_DDR || sp >= IMAGE_DDR + (1ULL << 38) || (pc & 1) || (sp & 15)) {
            error = 1;
        } else if ((*reg(P6D_BUSY) | *reg(P6D_DONE)) & (1ULL << slot)) {
            error = 2;
        } else {
            *reg(P6D_PC(slot)) = pc;
            *reg(P6D_SP(slot)) = sp;
            *reg(P6D_ARG(slot, 0)) = c->argument;
            fence();
            *reg(P6D_SUBMIT) = 1ULL << slot;
            error = *(volatile uint32_t *)reg(P6D_ERROR);
        }
        c->error = error;
        fence();
        previous = seq;
        c->acknowledged = seq;
    }
}
