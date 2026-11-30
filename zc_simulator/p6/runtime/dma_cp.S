/* Internal P6 experiment. Encoding: smart/sm_insns.cc + MATCH_SM_DMA_CP.
 * a0 -> 16 uint64_t descriptor words; v0/v1 hold the complete 128 bytes.
 * Matrix activation, 8-bit, 2D, normal transport; enhanced fence drains CP.
 */
.section .text
.option arch, +v
.global npu_dma_cp
npu_dma_cp:
    li t0, 0x6600
    csrs mstatus, t0
    li t0, 32
    vsetvli zero, t0, e32, m2, ta, ma
    vle32.v v0, (a0)
    .word 0x4020150b
    .word 0xf0000e0f
    fence rw,rw
    ret
