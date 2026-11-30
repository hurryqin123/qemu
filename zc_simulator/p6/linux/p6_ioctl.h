/* Internal P6 local experiment; independent of host-demo and production ABI. */
#ifndef P6_IOCTL_H
#define P6_IOCTL_H
#include <linux/types.h>
#include <linux/ioctl.h>

#define P6_DATA 4096
struct p6_info {
    __u32 card, ep, dies, ready;
    __u32 task_max_bytes, reserved;
    __u64 bar4, bar4_size, irqs, dma_iova, task_max_bytes64;
};
struct p6_dma {
    __u64 address;
    __u32 length, write;
    __u8 data[P6_DATA];
};
struct p6_atu {
    __u32 index, inbound;
    __u64 base, limit, target;
};
struct p6_task {
    __u64 source, dest, mask;
    __u64 bytes;
    __u32 id, sequence, status, reserved;
};
#define P6_INFO _IOR('p', 1, struct p6_info)
#define P6_DMA _IOWR('p', 2, struct p6_dma)
#define P6_ATU _IOW('p', 3, struct p6_atu)
#define P6_TASK _IOWR('p', 4, struct p6_task)
#endif
