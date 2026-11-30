/* Local P6 DDR visibility probe. No dispatcher completion ABI is exercised. */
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
    csrr t0, mhartid
    andi t0, t0, 31
    slli t0, t0, 16
    li sp, 0x4001000000
    sub sp, sp, t0
    call worker_main
    j park

.section .bss
.balign 16
firmware_stack:
    .space 8192
firmware_stack_top:

.section .tohost,"aw"
.balign 64
.global tohost
tohost: .dword 0
.balign 64
.global fromhost
fromhost: .dword 0
