OUTPUT_ARCH(riscv)
ENTRY(_start)
SECTIONS {
  . = 0x40000000;
  .text : { *(.text.start) *(.text*) }
  .rodata : { *(.rodata*) *(.srodata*) }
  .data : { *(.data*) *(.sdata*) }
  .tohost : { *(.tohost) }
  . = ALIGN(16);
  .bss : { *(.bss*) *(.sbss*) *(COMMON) }
}
