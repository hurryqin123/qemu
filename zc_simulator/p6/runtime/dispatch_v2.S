/* P6 task ABI probe: the dispatcher supplies SP and a0..a7. */
.section .text.start,"ax"
.global _start
_start:
    csrr t0, mhartid
    bnez t0, park
    la sp, firmware_stack_top
    la t0, trap_entry
    csrw mtvec, t0
    call firmware_main
park:
    j park
.global worker_entry
worker_entry:
    call worker_main
    j park

/* Expected bad MMIO loads use a fixed 32-bit instruction and resume at mepc+4. */
.balign 4
trap_entry:
    li t0, 0x20010000
    csrr t1, mcause
    sw t1, 0x40(t0)
    lw t1, 0x44(t0)
    addi t1, t1, 1
    sw t1, 0x44(t0)
    csrr t1, mepc
    addi t1, t1, 4
    csrw mepc, t1
    mret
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
