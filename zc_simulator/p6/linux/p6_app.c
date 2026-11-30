/* Internal local Linux P6 CP exercise, using Linux-assigned BARs and DMA IOVAs. */
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/file.h>
#include <time.h>
#include <unistd.h>
#include "p6_ioctl.h"
#include "p6_config.h"

#ifndef CARDS
#define CARDS 8
#endif
#ifndef DIES
#define DIES 8
#endif
static int devices[CARDS][2];
static struct p6_info info[CARDS][2];
static unsigned int task_id, copies;
static uint64_t bytes_copied;
static const uint64_t window = P6_WINDOW, ddr_offset = P6_DDR_OFFSET;
static const uint64_t inbound_offset = P6_INBOUND_OFFSET, low_base = P6_LOW_BASE, stride = P6_LOW_STRIDE;

#define REQUIRE(test) do { if (!(test)) { \
    fprintf(stderr, "P6_FAIL line=%u errno=%d %s\n", __LINE__, errno, strerror(errno)); \
    exit(1); } } while (0)

static uint64_t global_ddr(unsigned int die)
{
    return 0xc000000000ULL | (uint64_t)die << 40;
}

static void transfer(unsigned int card, unsigned int ep, uint64_t address,
                     uint8_t *data, unsigned int length, int write)
{
    while (length) {
        struct p6_dma dma = { .address = address, .length = length > P6_DATA ? P6_DATA : length,
                              .write = write };
        if (write)
            memcpy(dma.data, data, dma.length);
        REQUIRE(ioctl(devices[card][ep], P6_DMA, &dma) == 0);
        if (!write)
            memcpy(data, dma.data, dma.length);
        length -= dma.length;
        address += dma.length;
        data += dma.length;
    }
}

static void routes(void)
{
    for (unsigned int card = 0; card < CARDS; card++) {
        for (unsigned int ep = 0; ep < 2; ep++) {
            for (unsigned int die = 0; die < DIES; die++) {
                struct p6_atu atu = { .index = die, .inbound = 1,
                    .base = info[card][ep].bar4 + inbound_offset + die * window,
                    .target = global_ddr(die) + ddr_offset };
                atu.limit = atu.base + window - 1;
                REQUIRE(atu.limit < info[card][ep].bar4 + info[card][ep].bar4_size);
                REQUIRE(ioctl(devices[card][ep], P6_ATU, &atu) == 0);
            }
            for (unsigned int peer = 0; peer < CARDS; peer++) {
                if (peer == card)
                    continue;
                for (unsigned int peer_ep = 0; peer_ep < 2; peer_ep++) {
                    unsigned int index = peer * 2 + peer_ep;
                    struct p6_atu atu = { .index = index,
                        .base = (3ULL << 39) | (low_base + index * stride),
                        .target = info[peer][peer_ep].bar4 + inbound_offset };
                    atu.limit = atu.base + DIES * window - 1;
                    REQUIRE(ioctl(devices[card][ep], P6_ATU, &atu) == 0);
                }
            }
        }
    }
}

static void copy(unsigned int card, unsigned int peer, unsigned int chip,
                 unsigned int die, unsigned int ep, int read, unsigned int length)
{
    unsigned int local_die = (chip * 4 + die + 1) % DIES;
    unsigned int egress = chip ? P6_CHIP1_EP : P6_CHIP0_EP;
    unsigned int submit = 1 - egress;
    uint64_t local = global_ddr(local_die) + ddr_offset;
    uint64_t remote = global_ddr(die) + ddr_offset;
    uint64_t external = (1ULL << 44) | ((uint64_t)chip << 42) | (1ULL << 39) |
                        (low_base + (peer * 2 + ep) * stride + die * window);
    uint64_t source = read ? external : local, dest = read ? local : external;
    unsigned int sc = read ? peer : card, se = read ? ep : submit;
    unsigned int dc = read ? card : peer, de = read ? submit : ep;
    uint64_t sa = read ? remote : local, da = read ? local : remote;
    uint8_t *expected = malloc(length + 64), *actual = malloc(length + 64);
    uint8_t *poison = malloc(length + 64);
    unsigned int random = 0x9e3779b9u ^ (task_id + 1) ^ (card << 16) ^ (peer << 8) ^ die;
    uint64_t mask = 0;

    REQUIRE(expected && actual && poison);
    for (unsigned int d = 0; d < 4; d++)
        mask |= 0x3cULL << (chip * 24 + d * 6);
    memset(expected, 0x37, 32);
    for (unsigned int i = 0; i < length; i++) {
        random ^= random << 13;
        random ^= random >> 17;
        random ^= random << 5;
        expected[i + 32] = random;
    }
    memset(expected + length + 32, 0x73, 32);
    memset(poison, 0x59, length + 64);
    transfer(sc, se, sa - 32, expected, length + 64, 1);
    transfer(dc, de, da - 32, poison, length + 64, 1);
    uint64_t limit = info[card][submit].task_max_bytes64;
    unsigned int first_task = task_id;
    REQUIRE(limit && limit % 32 == 0 && limit <= 0x3ffffffe0ULL);
    for (uint64_t delta = 0; delta < length; delta += limit) {
        struct p6_task task = { .source = source + delta, .dest = dest + delta,
            .mask = mask, .bytes = length - delta > limit ? limit : length - delta,
            .id = ++task_id };
        REQUIRE(ioctl(devices[card][submit], P6_TASK, &task) == 0);
        REQUIRE(task.status == 2);
    }
    REQUIRE(task_id - first_task == (length + limit - 1) / limit);
    memcpy(poison + 32, expected + 32, length);
    for (unsigned int reader = 0; reader < 2; reader++) {
        transfer(dc, reader, da - 32, actual, length + 64, 0);
        REQUIRE(memcmp(actual, poison, length + 64) == 0);
    }
    transfer(sc, se ^ 1, sa - 32, actual, length + 64, 0);
    REQUIRE(memcmp(actual, expected, length + 64) == 0);
    copies++;
    bytes_copied += length;
    if (copies <= 2 || length > 16384)
        printf("P6_CP card=%u peer=%u chip=%u die=%u ep=%u read=%d bytes=%u "
               "tasks=%u limit=%llu source=0x%llx dest=0x%llx noc=0x%llx pci=0x%llx inbound=0x%llx\n",
               card, peer, chip, die, ep, read, length, task_id - first_task, (unsigned long long)limit,
               (unsigned long long)source, (unsigned long long)dest,
               (unsigned long long)((3ULL << 39) | (external & ((1ULL << 39) - 1))),
               (unsigned long long)(info[peer][ep].bar4 + inbound_offset + die * window),
               (unsigned long long)remote);
    free(expected);
    free(actual);
    free(poison);
}

int main(int argc, char **argv)
{
    unsigned int pairs = 0;
    int lock = open("/tmp/p6-lab.lock", O_CREAT | O_RDWR, 0600);
    REQUIRE(lock >= 0 && flock(lock, LOCK_EX) == 0);
    setvbuf(stdout, NULL, _IONBF, 0);
    for (unsigned int card = 0; card < CARDS; card++) {
        for (unsigned int ep = 0; ep < 2; ep++) {
            char name[64];
            snprintf(name, sizeof(name), "/dev/p6_c%u_e%u", card, ep);
            devices[card][ep] = open(name, O_RDWR);
            REQUIRE(devices[card][ep] >= 0);
            unsigned int tries = 0;
            do {
                REQUIRE(ioctl(devices[card][ep], P6_INFO, &info[card][ep]) == 0);
                REQUIRE(++tries < 3000);
                if (!info[card][ep].ready)
                    usleep(10000);
            } while (!info[card][ep].ready);
            REQUIRE(info[card][ep].card == card && info[card][ep].ep == ep &&
                    info[card][ep].dies == DIES && info[card][ep].bar4_size == P6_BAR_SIZE &&
                    info[card][ep].task_max_bytes64 && info[card][ep].task_max_bytes64 % 32 == 0);
            printf("P6_ENDPOINT card=%u ep=%u bar4=0x%llx size=0x%llx dma_iova=0x%llx\n", card, ep,
                   (unsigned long long)info[card][ep].bar4,
                   (unsigned long long)info[card][ep].bar4_size,
                   (unsigned long long)info[card][ep].dma_iova);
        }
    }
    routes();
    if (argc == 2 && !strcmp(argv[1], "init")) {
        printf("P6_LINUX_READY cards=%u dies=%u endpoints=%u\n", CARDS, DIES, CARDS * 2);
        return 0;
    }
    if (argc > 1) {
        unsigned int values[7];
        if (argc != 9 || strcmp(argv[1], "copy")) {
            fprintf(stderr, "Usage: p6_app [init | copy card peer chip die ep read bytes]\n");
            return 2;
        }
        for (unsigned int i = 0; i < 7; i++) {
            char *end;
            errno = 0;
            unsigned long value = strtoul(argv[i + 2], &end, 0);
            REQUIRE(!errno && *argv[i + 2] && !*end && value <= UINT32_MAX);
            values[i] = value;
        }
        REQUIRE(values[0] < CARDS && values[1] < CARDS && values[0] != values[1] &&
                values[2] < DIES / 4 && values[3] < DIES && values[4] < 2 && values[5] < 2 &&
                values[6] && values[6] % 32 == 0 && values[6] <= window - 32 &&
                values[6] <= UINT32_MAX - 64);
        copy(values[0], values[1], values[2], values[3], values[4], values[5], values[6]);
        printf("P6_COPY_PASS bytes=%u cp_tasks=%u\n", values[6], task_id);
        return 0;
    }
    for (unsigned int card = 0; card < CARDS; card++) {
        for (unsigned int peer = 0; peer < CARDS; peer++) {
            if (card == peer)
                continue;
            pairs++;
            for (unsigned int chip = 0; chip < DIES / 4; chip++) {
                for (unsigned int ep = 0; ep < 2; ep++) {
                    copy(card, peer, chip, ep ? DIES - 1 : 0, ep, 0, window >= 576 ? 544 : 32);
                    copy(card, peer, chip, ep ? 0 : DIES - 1, ep, 1, 32);
                }
            }
        }
        printf("P6_CARD_PASS card=%u\n", card);
    }
    for (unsigned int die = 0; die < DIES; die++) {
        for (unsigned int ep = 0; ep < 2; ep++)
            copy(0, CARDS - 1, die / 4, die, ep, 0, 32);
    }
    unsigned int large = window - 32 < (1U << 20) + 544 ?
                         window - 32 : (1U << 20) + 544;
    copy(0, CARDS - 1, DIES / 4 - 1, DIES - 1, 1, 0, large);
    copy(0, CARDS - 1, DIES / 4 - 1, DIES - 1, 0, 1, large);
    for (unsigned int card = 0; card < CARDS; card++) {
        for (unsigned int ep = 0; ep < 2; ep++) {
            REQUIRE(ioctl(devices[card][ep], P6_INFO, &info[card][ep]) == 0);
            REQUIRE(info[card][ep].irqs > 0);
            printf("P6_IRQ card=%u ep=%u count=%llu\n", card, ep,
                   (unsigned long long)info[card][ep].irqs);
            close(devices[card][ep]);
        }
    }
    printf("P6_LINUX_PASS cards=%u dies=%u endpoints=%u directed_pairs=%u copies=%u "
           "cp_tasks=%u bytes=%llu\n", CARDS, DIES, CARDS * 2, pairs, copies,
           task_id, (unsigned long long)bytes_copied);
    return 0;
}
