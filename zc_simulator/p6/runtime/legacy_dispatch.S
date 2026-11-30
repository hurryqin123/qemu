/* Legacy four-die dispatcher regression: 24 slots, no P6 dispatcher option. */
.section .text.start,"ax"
.global _start
_start:
    csrr t0, mhartid
    bnez t0, park
    li s0, 0x7c000000
    li t0, 1
    li t1, 0xfff0
    add t1, s0, t1
    sd t0, 0(t1)
    la t0, worker
    sd t0, 0xa0(s0)
    li t0, 1
    sd t0, 0(s0)
wait:
    ld t0, 8(s0)
    bnez t0, wait
    li t0, 0
    addi t1, s0, 0x10
check:
    lw t2, 0(t1)
    addi t0, t0, 1
    bne t2, t0, park
    addi t1, t1, 4
    li t2, 24
    bltu t0, t2, check
    fence rw,rw
    la t1, tohost
    li t0, 1
    sd t0, 0(t1)
park:
    j park
worker:
    csrr t0, mhartid
    srli t1, t0, 5
    li t2, 6
    mul t1, t1, t2
    andi t0, t0, 31
    li t2, 16
    bltu t0, t2, mcu
    addi t0, t0, -14
    j slot
mcu:
    addi t0, t0, -1
slot:
    add t0, t0, t1
    addi t1, t0, 1
    slli t0, t0, 2
    li t2, 0x7c000010
    add t2, t2, t0
    sw t1, 0(t2)
    j park
.section .tohost,"aw"
.balign 64
.global tohost
tohost: .dword 0
.balign 64
.global fromhost
fromhost: .dword 0
