/* Internal P6 transport state. Guest hardware addresses remain unchanged. */
#ifndef ZC_P6_PERIPHERAL_H
#define ZC_P6_PERIPHERAL_H
#include <stdint.h>
#include <stddef.h>
#define P6P_OFFSET 0x320000
#define P6P_ADDRESS (0x20000000ULL + P6P_OFFSET)
#define P6P_MAGIC 0x50365048U
#define P6P_MAILBOX 64
#define P6P_DIE_SIZE (6 * 0x68)
#define P6P_IRQ_LEVEL 0x1800
#define P6P_IRQ_SEQUENCE 0x1810
#define P6P_SIZE 0x2000
static inline uint32_t p6p_le(uint32_t v)
{
#if __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
    return __builtin_bswap32(v);
#else
    return v;
#endif
}
static inline uint32_t p6p_get(const uint8_t *p, unsigned off)
{
    return p6p_le(__atomic_load_n((const uint32_t *)(p + off), __ATOMIC_ACQUIRE));
}
static inline void p6p_set(uint8_t *p, unsigned off, uint32_t v)
{
    __atomic_store_n((uint32_t *)(p + off), p6p_le(v), __ATOMIC_RELEASE);
}
/* CAS keeps simultaneous remote trigger and local W1C from losing updates. */
static inline void p6p_bits(uint8_t *p, unsigned off, uint32_t clear, uint32_t set)
{
    uint32_t *word = (uint32_t *)(p + off);
    uint32_t old = __atomic_load_n(word, __ATOMIC_ACQUIRE), next;
    do {
        next = p6p_le((p6p_le(old) & ~clear) | set);
    } while (!__atomic_compare_exchange_n(word, &old, next, 0,
                                          __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE));
}
static inline void p6p_changed(uint8_t *p, unsigned off)
{
    /* The value is a generation, never a pending count. Wrap is intentional. */
    uint32_t *word = (uint32_t *)(p + off);
    uint32_t old = __atomic_load_n(word, __ATOMIC_ACQUIRE), next;
    do {
        next = p6p_le(p6p_le(old) + 1);
    } while (!__atomic_compare_exchange_n(word, &old, next, 0,
                                          __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE));
}
static inline int p6p_mailbox(uint8_t *p, unsigned linear_die, uint64_t local,
                              size_t len, uint8_t *bytes, int write)
{
    if (linear_die >= 8 || len != 4 || (local & 3) ||
        local < 0x18019000 || local >= 0x18019000 + 6 * 0x68)
        return 0;
    unsigned off = (unsigned)(local - 0x18019000);
    unsigned bank = off / 0x68, reg = off % 0x68;
    unsigned base = P6P_MAILBOX + linear_die * P6P_DIE_SIZE + bank * 0x68;
    uint32_t v = 0;
    if (write) {
        for (unsigned i = 0; i < 4; ++i) v |= (uint32_t)bytes[i] << (i * 8);
        if (reg == 0) p6p_bits(p, base, v, 0);
        else if (reg == 4) p6p_set(p, base + reg, v);
        else if ((reg - 8) % 12 < 8) p6p_set(p, base + reg, v);
        else if (v) p6p_bits(p, base, 0, 1U << ((reg - 16) / 12));
        p6p_changed(p, 16 + linear_die * 4);
    } else {
        if (reg < 8 || (reg - 8) % 12 < 8) v = p6p_get(p, base + reg);
        for (unsigned i = 0; i < 4; ++i) bytes[i] = v >> (i * 8);
    }
    return 1;
}
#endif
