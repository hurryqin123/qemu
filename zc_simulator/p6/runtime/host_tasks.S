/* Local P6 Host task firmware; dispatcher v2 supplies worker SP and arguments. */
.section .text.start,"ax"
.global _start
_start:
    csrr t0, mhartid
    bnez t0, park
    la sp, firmware_stack_top
    call firmware_main
park:
    j park
.global worker_entry
worker_entry:
    call worker_main
    j park
#if P6_TASK_MAILBOX
.global notify_receiver_entry
notify_receiver_entry:
    call notify_receiver_main
    j park
#include "irq_context.inc"
p6_irq_wrapper notify_irq_entry, notify_irq_main
#endif
.section .bss
.balign 16
firmware_stack: .space 8192
firmware_stack_top:
.section .tohost,"aw"
.balign 64
.global tohost
tohost: .dword 0
.balign 64
.global fromhost
fromhost: .dword 0
