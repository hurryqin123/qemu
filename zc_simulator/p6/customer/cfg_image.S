/* A caller-supplied flat BIN: emits its real mhartid and returns to dispatcher. */
.section .text.start,"ax"
.global _start
_start:
    fence.i
    csrr t0,mhartid
    andi t1,t0,31
    li t2,0x4000700000
    slli t1,t1,3
    add t2,t2,t1
    sd t0,0(t2)
    fence rw,rw
    li t0,0x7c010030
    sw zero,0(t0)
1:  j 1b
