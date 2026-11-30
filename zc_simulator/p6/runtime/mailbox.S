/* Internal P6 mailbox probe: preserve integer context across an ECLIC ISR. */
.section .text.start,"ax"
.global _start
_start:
    csrr t0,mhartid
    bnez t0,park
    la sp,firmware_stack_top
    la t0,manager_trap
    csrw mtvec,t0
    call firmware_main
park:
    j park
.global worker_entry
worker_entry:
    call worker_main
    j park
.balign 4
.global irq_entry
irq_entry:
    addi sp,sp,-256
    sd x1,8(sp)
    sd x3,24(sp)
    sd x4,32(sp)
    sd x5,40(sp)
    sd x6,48(sp)
    sd x7,56(sp)
    sd x8,64(sp)
    sd x9,72(sp)
    sd x10,80(sp)
    sd x11,88(sp)
    sd x12,96(sp)
    sd x13,104(sp)
    sd x14,112(sp)
    sd x15,120(sp)
    sd x16,128(sp)
    sd x17,136(sp)
    sd x18,144(sp)
    sd x19,152(sp)
    sd x20,160(sp)
    sd x21,168(sp)
    sd x22,176(sp)
    sd x23,184(sp)
    sd x24,192(sp)
    sd x25,200(sp)
    sd x26,208(sp)
    sd x27,216(sp)
    sd x28,224(sp)
    sd x29,232(sp)
    sd x30,240(sp)
    sd x31,248(sp)
    call irq_main
    ld x1,8(sp)
    ld x3,24(sp)
    ld x4,32(sp)
    ld x5,40(sp)
    ld x6,48(sp)
    ld x7,56(sp)
    ld x8,64(sp)
    ld x9,72(sp)
    ld x10,80(sp)
    ld x11,88(sp)
    ld x12,96(sp)
    ld x13,104(sp)
    ld x14,112(sp)
    ld x15,120(sp)
    ld x16,128(sp)
    ld x17,136(sp)
    ld x18,144(sp)
    ld x19,152(sp)
    ld x20,160(sp)
    ld x21,168(sp)
    ld x22,176(sp)
    ld x23,184(sp)
    ld x24,192(sp)
    ld x25,200(sp)
    ld x26,208(sp)
    ld x27,216(sp)
    ld x28,224(sp)
    ld x29,232(sp)
    ld x30,240(sp)
    ld x31,248(sp)
    addi sp,sp,256
    mret
.balign 4
.global manager_trap
manager_trap:
    addi sp,sp,-32
    sd t0,0(sp)
    sd t1,8(sp)
    li t0,0x20010000
    csrr t1,mcause
    sw t1,0x40(t0)
    lw t1,0x44(t0)
    addi t1,t1,1
    sw t1,0x44(t0)
    csrr t1,mepc
    addi t1,t1,4
    csrw mepc,t1
    ld t0,0(sp)
    ld t1,8(sp)
    addi sp,sp,32
    mret
.option push
.option norvc
.global bad_load
bad_load:
    lw t0,0(a0)
    ret
.global bad_store
bad_store:
    sw zero,0(a0)
    ret
.global bad_wide
bad_wide:
    sd zero,0(a0)
    ret
.global bad_byte
bad_byte:
    sb zero,0(a0)
    ret
.option pop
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
