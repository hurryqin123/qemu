/* Non-P6 runtime regression: bank2/channel7 -> die0 NPU0 IRQ19. */
.section .text.start,"ax"
.global _start
_start:
    csrr t0,mhartid
    bnez t0,park
    li s0,0x7c000000
    la t0,worker
    sd t0,0xa0(s0)
    li t0,2
    sd t0,0xa8(s0)
    li t0,1
    sd t0,0(s0)
    li s1,0x20010000
wait_ready:
    lw t0,0(s1)
    beqz t0,wait_ready
    li t1,0x18019000
    li t0,0x5162ab34
    sw t0,0x12c(t1)
    not t0,t0
    sw t0,0x130(t1)
    fence rw,rw
    li t0,1
    sw t0,0x134(t1)
wait_done:
    ld t0,8(s0)
    bnez t0,wait_done
    lw t0,0x18(s0)
    bnez t0,park
    lw t0,4(s1)
    li t1,0x5162ab34
    bne t0,t1,park
    lw t0,8(s1)
    li t1,16
    bne t0,t1,park
    li t0,1
    sw t0,12(s1)
    la t1,tohost
    sd t0,0(t1)
park:
    j park
worker:
    la t0,handler
    csrw mtvec,t0
    li t1,0x0902104c
    li t0,1
    sb t0,1(t1)
    sb zero,2(t1)
    li t0,0x80
    sb t0,3(t1)
    li t1,0x18019000
    sw t0,0xd4(t1)
    li t0,0x800
    csrs mie,t0
    li t0,8
    csrs mstatus,t0
    li t1,0x20010000
    li t0,1
    sw t0,0(t1)
wait_irq:
    wfi
    j wait_irq
.balign 4
handler:
    csrr t0,mcause
    li t1,0x8000000000000013
    bne t0,t1,park
    li t1,0x18019000
    lw t0,0x12c(t1)
    li t2,0x20010000
    sw t0,4(t2)
    csrr t0,mhartid
    sw t0,8(t2)
    li t0,0x80
    sw t0,0xd0(t1)
    fence rw,rw
    li t1,0x7c000018
    sw zero,0(t1)
    j park
.section .tohost,"aw"
.balign 64
.global tohost
tohost: .dword 0
.balign 64
.global fromhost
fromhost: .dword 0
