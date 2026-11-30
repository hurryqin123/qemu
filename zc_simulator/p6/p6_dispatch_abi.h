/* Internal P6 experiment: offsets relative to SM_DISPATCH_BASE. */
#ifndef P6_DISPATCH_ABI_H
#define P6_DISPATCH_ABI_H
#define P6D_BASE 0x10000
#define P6D_END 0x13000
#define P6D_MAGIC 0x50364432
#define P6D_VERSION 2
#define P6D_CAPACITY (P6D_BASE + 8)
#define P6D_ERROR (P6D_BASE + 12)
#define P6D_BUSY (P6D_BASE + 16)
#define P6D_DONE (P6D_BASE + 24)
#define P6D_SUBMIT (P6D_BASE + 32)
#define P6D_ACK (P6D_BASE + 40)
#define P6D_COMPLETE (P6D_BASE + 48)
#define P6D_SLOT(i) (0x11000 + (i) * 0x80)
#define P6D_PC(i) P6D_SLOT(i)
#define P6D_SP(i) (P6D_SLOT(i) + 8)
#define P6D_ARG(i, a) (P6D_SLOT(i) + 16 + (a) * 8)
#define P6D_EXIT(i) (P6D_SLOT(i) + 0x50)
#define P6D_GENERATION(i) (P6D_SLOT(i) + 0x54)
#define P6D_HART(i) (P6D_SLOT(i) + 0x58)
#define P6D_ERR_ACCESS 1
#define P6D_ERR_MASK 2
#define P6D_ERR_BUSY 3
#define P6D_ERR_TASK 4
#define P6D_ERR_CALLER 5
#define P6D_ERR_UNACKED 6
#define P6D_ERR_OVERFLOW 7
#endif
