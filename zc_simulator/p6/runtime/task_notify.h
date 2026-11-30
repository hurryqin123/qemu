/* Internal P6 CP task notification; private DDR0 diagnostics, no Host ABI change. */
#ifndef P6_TASK_NOTIFY_H
#define P6_TASK_NOTIFY_H
#include <stdint.h>
#ifndef P6_TASK_MAILBOX
#define P6_TASK_MAILBOX 0
#endif
#define P6N_BASE 0x20200800ULL
#define P6N_MAGIC 0x50364e31U
#define P6N_READY 0x04
#define P6N_SEQUENCE 0x08
#define P6N_IRQS 0x0c
#define P6N_EXPECTED 0x10
#define P6N_RECEIVED 0x18
#define P6N_DISPATCHED 0x20
#define P6N_CHANNELS 0x28
#define P6N_HART 0x2c
#define P6N_ERROR 0x30
/* Used only by integration firmware built with P6_NOTIFY_TEST_HOOKS. */
#define P6N_TEST_HOLD 0x34
#define P6N_RECLAIMED 0x38
#define P6N_FLAGS 0x40
#define P6N_HARTS 0x100
#define P6N_SIZE 0x1c0
#if P6_TASK_MAILBOX
extern void notify_receiver_entry(void);
void task_notify_prepare(uint64_t mask, uint32_t sequence);
void task_notify_worker(unsigned slot);
void task_notify_wait(uint64_t mask);
#else
static inline void task_notify_prepare(uint64_t mask, uint32_t sequence)
{ (void)mask; (void)sequence; }
static inline void task_notify_worker(unsigned slot) { (void)slot; }
static inline void task_notify_wait(uint64_t mask) { (void)mask; }
#endif
#endif
