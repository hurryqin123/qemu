/* This ELF only boots the example software monitor; payloads arrive over PCIe. */
.section .text.start,"ax"
.global _start
_start:
    csrr t0,mhartid
    bnez t0,1f
    la sp,monitor_stack_top
    call monitor_main
1:  j 1b
.section .bss
.balign 16
monitor_stack: .space 8192
monitor_stack_top:
.section .tohost,"aw"
.balign 64
.global tohost
tohost: .dword 0
.balign 64
.global fromhost
fromhost: .dword 0
