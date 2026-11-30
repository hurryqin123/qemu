/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Internal P6 experiment shared with the bare-metal dispatcher firmware. */
#ifndef HW_MISC_ZC_P6_TASK_H
#define HW_MISC_ZC_P6_TASK_H

#define P6T_MAGIC 0x50365451
#define P6T_READY 0x50365452
#define P6T_VERSION 1
#define P6T_DEPTH 1
#define P6T_BASE 0x20200000UL
#define P6T_SIZE 0x480
/* uint32_t word count times four, rounded down to CP's 32-byte alignment. */
#define P6T_FORMAT_MAX_BYTES (0xfffffff8ULL * 4)
#define P6T_COMPAT_MAX_BYTES 0xffffffe0U
#define P6T_LEGACY_MAX_BYTES (16U << 10)
#define P6T_CP_CHUNK_BYTES (16U << 10)
#define P6T_STACK_LOW 0xfa0000UL
#define P6T_STACK_TOP 0x1000000UL
#define P6T_OFF_MAGIC 0x00
#define P6T_OFF_VERSION 0x04
#define P6T_OFF_CARD 0x08
#define P6T_OFF_EPOCH 0x0c
#define P6T_OFF_CAPACITY 0x10
#define P6T_OFF_READY 0x14
#define P6T_OFF_STATE 0x18
#define P6T_OFF_SEQUENCE 0x1c
#define P6T_OFF_EP 0x20
#define P6T_OFF_EP_EPOCH 0x24
#define P6T_OFF_ID 0x28
#define P6T_OFF_OPCODE 0x2c
#define P6T_OFF_MASK 0x30
#define P6T_OFF_SOURCE 0x38
#define P6T_OFF_DEST 0x40
#define P6T_OFF_WORDS 0x48
#define P6T_OFF_SEED 0x4c
#define P6T_OFF_GATE 0x50
#define P6T_OFF_EXIT 0x58
/* Optional v1 extensions: firmware capability and QEMU configured ceiling. */
#define P6T_OFF_FW_MAX_BYTES 0x5c
#define P6T_OFF_MAX_BYTES 0x78
#define P6T_IDLE 0
#define P6T_SUBMITTED 1
#define P6T_DONE 2
#define P6T_FAILED 3
#define P6T_RUNNING 4
#define P6T_XOR32 1
#define P6T_DMA_CP 2
/* Legacy counts saturate; SLOTS64 holds full byte counts and progress. */
#define P6T_OFF_CP_MASK 0x70
#define P6T_OFF_CP_SLOTS 0x80
#define P6T_OFF_CP_SLOTS32 0x100
#define P6T_OFF_CP_COUNTS 0x200
/* Optional v1 extension; zero means this extension is unavailable. */
#define P6T_OFF_FW_MAX_BYTES64 0x2c0
#define P6T_OFF_MAX_BYTES64 0x2c8
#define P6T_OFF_CP_SLOTS64 0x300
/* Four NPU slots in each group of two MCU and four NPU slots. */
#define P6T_NPU_MASK 0xf3cf3cf3cf3cULL

#endif
