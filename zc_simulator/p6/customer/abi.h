/* Internal local experiment: example SOFTWARE boot monitor, not a silicon ABI. */
#ifndef P6_IMAGE_ABI_H
#define P6_IMAGE_ABI_H
#include <stdint.h>
#define IMAGE_CONTROL 0x20020000ULL
#define IMAGE_READY 0x5036494dU
#define IMAGE_COMMAND (IMAGE_CONTROL + 0x100)
#define IMAGE_BOOT_COUNT (IMAGE_CONTROL + 0x200)
#define IMAGE_BOOT_TABLE (IMAGE_CONTROL + 0x400)
#define IMAGE_DDR 0x4000000000ULL
#define IMAGE_MCU (IMAGE_DDR + 0x1000000)
#define IMAGE_NPU (IMAGE_DDR + 0x1100000)
#define IMAGE_MCU_SP (IMAGE_DDR + 0x1200000)
#define IMAGE_NPU_SP (IMAGE_DDR + 0x1210000)
#define IMAGE_RECORD (IMAGE_DDR + 0x500000)
#define IMAGE_CONFIG (IMAGE_DDR + 0x520000)
#define IMAGE_SOURCE (IMAGE_DDR + 0x600000)
#define IMAGE_MBOX 0x18019000ULL
struct image_command {
    uint64_t sequence, slot, pc, sp, argument, acknowledged, error, reserved;
};
struct image_config {
    uint64_t source, destination, notify, bytes, sequence;
};
struct image_record {
    uint64_t ready, sequence, hart, cause, sender, error;
    uint64_t build;
};
#endif
