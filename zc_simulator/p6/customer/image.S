/* Dispatcher supplies SP/a0. Clear BSS and instruction cache on every launch. */
.section .text.start,"ax"
.global _start
_start:
    csrci mstatus,8
    fence.i
    la t0,__bss_start
    la t1,__bss_end
1:  bgeu t0,t1,2f
    sd zero,0(t0)
    addi t0,t0,8
    j 1b
2:  call image_main
3:  j 3b
#include "../runtime/irq_context.inc"
p6_irq_wrapper image_irq_entry, image_irq
