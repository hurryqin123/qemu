/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Internal local P6 experiment. This is a software interface, not an IP ABI.
 * A card owns the backing; each PCI function owns its window and DMA requester.
 * test-memory-only is deliberately required until the model protocol is ready.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/bswap.h"
#include "qemu/cutils.h"
#include "qemu/error-report.h"
#include "qemu/memfd.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "qemu/atomic.h"
#include "hw/misc/zc-p6-task.h"
#include "hw/misc/zc-p6-peripheral.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev.h"
#include "hw/pci/pci_device.h"
#include "hw/pci/pcie.h"
#include "hw/pci/pci_bridge.h"
#include "hw/pci/msix.h"
#include "migration/vmstate.h"
#include "system/reset.h"
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>

#define TYPE_ZC_SIM_CARD "zc-sim-card"
#define TYPE_ZC_PCIE_P6 "zc-pcie-p6"
OBJECT_DECLARE_SIMPLE_TYPE(ZCP6Card, ZC_SIM_CARD)
OBJECT_DECLARE_SIMPLE_TYPE(ZCP6EP, ZC_PCIE_P6)

#define P6_DIES 8
#define P6_DDR0_BASE 0x20000000ULL
#define P6_DDR0_SIZE (1ULL << 30)
#define P6_DDR1_BASE 0x4000000000ULL
#define P6_DDR1_SIZE (1ULL << 38)
#define P6_WINDOW_SIZE (1ULL << 25)
#define P6_GLOBAL (1ULL << 39)
#define P6_DMA_CHUNK 4096

enum {
    P6_SESSION_NONE, P6_SESSION_STARTING, P6_SESSION_RUNNING,
    P6_SESSION_EXITED, P6_SESSION_FAILED,
};
enum {
    P6_CTL_READY = 1, P6_CTL_EXIT, P6_CTL_ERROR, P6_CTL_PONG, P6_CTL_PING,
};

typedef struct P6Memory {
    int fd;
    uint8_t *data;
    uint64_t size;
} P6Memory;

typedef struct P6Task {
    uint32_t id, opcode, words, seed;
    uint32_t ep_id, ep_epoch, card_epoch, sequence, status, exit_code;
    uint64_t mask, source, dest, gate;
    uint64_t route_signature;
} P6Task;

typedef struct P6HDMA {
    uint32_t r[0xac / 4];
    uint64_t src, dst, desc, signature;
    uint32_t remaining, elements, desc_control;
    bool busy, linked;
} P6HDMA;

struct ZCP6Card {
    DeviceState parent_obj;
    uint32_t card_id, chip_num, die_num, pcie_gen, epoch;
    bool test_memory_only;
    bool task_queue;
    bool pcie_p2p;
    bool firmware_pcie;
    bool access_trace;
    uint64_t trace_sequence;
    uint32_t chip0_ep, chip1_ep;
    char *memory_export_socket;
    char *session_socket;
    int session_fd;
    QEMUTimer *session_timer;
    QEMUTimer *task_timer;
    QEMUTimer *proxy_timer;
    QEMUTimer *hardware_timer;
    uint32_t session_state, session_error, session_exit, session_timeout_ms;
    uint32_t ping_sequence;
    bool ping_pending, boot_reset_pending;
    int64_t session_deadline, startup_deadline, ping_at;
    P6Memory ddr0, ddr1[P6_DIES];
    P6Task active_task;
    bool task_active;
    unsigned task_next_ep;
    uint32_t task_timeout_ms;
    uint64_t task_max_bytes, task_progress;
    int64_t task_deadline;
    /* Non-owning; endpoints hold a strong link to this card. */
    struct ZCP6EP *ep[2];
};

struct ZCP6EP {
    PCIDevice parent_obj;
    ZCP6Card *card;
    uint32_t ep_id, epoch, error;
    uint64_t peer_bar_size, window_bar_size;
    MemoryRegion bar0, bar2, bar4;
    QEMUTimer *timer;
    uint64_t window;
    bool window_enabled, busy;
    uint64_t device_addr, host_iova;
    uint32_t length, command, request_id, status, completed;
    uint32_t dma_card_epoch;
    uint64_t dma_device_addr, dma_host_iova;
    uint32_t dma_length, dma_command;
    P6Task task_stage, task_pending, task_result;
    bool task_queued, task_completed;
    uint32_t task_error, task_sequence;
    uint32_t outbound[32][9], inbound[32][9];
    uint64_t p2p_requests, p2p_bytes, p2p_errors;
    uint64_t last_syspa, last_noc, last_pcie, last_target;
    uint64_t route_generation;
    P6HDMA hdma[16];
    QEMUTimer *hdma_timer;
};

/* BQL owned. P6 card IDs do not share the legacy P3 namespace. */
static GSList *p6_cards;

static void p6_session_fail(ZCP6Card *card, uint32_t reason);
static void p6_session_tick(void *opaque);
static void p6_session_restart(ZCP6Card *card);
static void p6_task_tick(void *opaque);
static void p6_tasks_fail(ZCP6Card *card, uint32_t reason);
static bool p6_data_available(ZCP6Card *card);
static uint8_t *p6_local(ZCP6Card *card, uint64_t addr, uint64_t len);
static bool p6_task_buffer(ZCP6Card *card, uint64_t addr, uint64_t len);
static void p6_hdma_cancel(ZCP6EP *ep);
static uint32_t p6_hdma_read(ZCP6EP *ep, hwaddr addr);
static void p6_hdma_write(ZCP6EP *ep, hwaddr addr, uint32_t value);
static void p6_hardware_tick(void *opaque);

/* BQL serializes lines; tracing never changes transaction/epoch state. */
static void G_GNUC_PRINTF(4, 5)
p6_trace(ZCP6Card *card, ZCP6EP *ep, const char *event,
         const char *fields, ...)
{
    va_list ap;
    g_autofree char *payload = NULL;

    if (!card->access_trace) {
        return;
    }
    va_start(ap, fields);
    payload = g_strdup_vprintf(fields, ap);
    va_end(ap);
    fprintf(stderr, "{\"event\":\"%s\",\"platform\":\"p6\","
            "\"card\":%u,\"ep\":%d,\"epoch\":%u,\"ep_epoch\":%u,"
            "\"request\":%" PRIu64 ",\"timestamp_ns\":%" PRId64 ",%s}\n",
            event, card->card_id, ep ? (int)ep->ep_id : -1, card->epoch,
            ep ? ep->epoch : 0, ++card->trace_sequence,
            qemu_clock_get_ns(QEMU_CLOCK_REALTIME), payload);
}

static void p6_bar_trace(ZCP6EP *ep, unsigned bar, uint64_t off,
                         unsigned size, uint32_t value, bool write,
                         uint64_t target, bool valid, bool accepted,
                         const char *path)
{
    uint64_t base;

    if (!ep->card->access_trace) {
        return;
    }
    base = pci_get_bar_addr(&ep->parent_obj, bar);
    p6_trace(ep->card, ep, bar ? "bar_inbound" : "p6_bar0",
             "\"actor\":\"host_cpu_mmio\",\"operation\":\"%s\",\"bar\":%u,"
             "\"bar_offset\":\"0x%" PRIx64 "\",\"bus_addr\":\"0x%" PRIx64 "\","
             "\"bus_addr_valid\":%s,\"device_addr\":\"0x%" PRIx64 "\","
             "\"device_addr_valid\":%s,\"size\":%u,\"value\":\"0x%08x\","
             "\"path\":\"%s\",\"result\":\"%s\"",
             write ? "write" : "read", bar, off,
             base == PCI_BAR_UNMAPPED ? 0 : base + off,
             base == PCI_BAR_UNMAPPED ? "false" : "true", target,
             valid ? "true" : "false", size, value, path,
             bar == 0 ? "returned" : accepted ? "ok" : "rejected");
}

/* Only P6 uses this opt-in route and the isolated model proxy. */
#include "zc-pcie-p6-route.h"
#include "zc-pcie-p6-hdma.h"

static void p6_memory_clear(P6Memory *mem)
{
    if (mem->data) {
        munmap(mem->data, mem->size);
        mem->data = NULL;
    }
    if (mem->fd >= 0) {
        close(mem->fd);
        mem->fd = -1;
    }
}

static bool p6_memory_init(P6Memory *mem, const char *name, uint64_t size,
                           Error **errp)
{
    void *ptr;

    mem->size = size;
    mem->fd = qemu_memfd_create(name, size, false, 0,
        F_SEAL_GROW | F_SEAL_SHRINK | F_SEAL_SEAL, errp);
    if (mem->fd < 0) {
        return false;
    }
    ptr = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, mem->fd, 0);
    if (ptr == MAP_FAILED) {
        error_setg_errno(errp, errno, "P6 cannot map %s", name);
        p6_memory_clear(mem);
        return false;
    }
    mem->data = ptr;
    return true;
}

/* Decode declared card memory only. Never fall back to Host DMA. */
static uint8_t *p6_local(ZCP6Card *card, uint64_t addr, uint64_t len)
{
    uint64_t offset;
    unsigned chip, die;

    if (!len || addr > UINT64_MAX - (len - 1)) {
        return NULL;
    }
    if (addr >= P6_DDR0_BASE && addr - P6_DDR0_BASE < P6_DDR0_SIZE) {
        offset = addr - P6_DDR0_BASE;
        return len <= P6_DDR0_SIZE - offset ? card->ddr0.data + offset : NULL;
    }
    if (!(addr & P6_GLOBAL) || addr >> 44) {
        return NULL;
    }
    chip = (addr >> 42) & 3;
    die = (addr >> 40) & 3;
    offset = addr & (P6_GLOBAL - 1);
    if (chip >= card->chip_num || die >= card->die_num ||
        offset < P6_DDR1_BASE || offset - P6_DDR1_BASE >= P6_DDR1_SIZE) {
        return NULL;
    }
    offset -= P6_DDR1_BASE;
    return len <= P6_DDR1_SIZE - offset ?
           card->ddr1[chip * 4 + die].data + offset : NULL;
}

/* Shared DDR export; the optional supervisor keeps the control socket open. */
static bool p6_export_memory(ZCP6Card *card, Error **errp)
{
    const char *path = card->session_socket ? card->session_socket :
                                            card->memory_export_socket;
    struct sockaddr_un address = { .sun_family = AF_UNIX };
    uint8_t packet[32 + 16 * (1 + P6_DIES)] = { 0 };
    union {
        struct cmsghdr align;
        char bytes[CMSG_SPACE(sizeof(int) * (1 + P6_DIES))];
    } control = { 0 };
    int fds[1 + P6_DIES], fd;
    unsigned count = 1 + card->chip_num * card->die_num;
    struct iovec iov = { .iov_base = packet, .iov_len = 32 + 16 * count };
    struct msghdr msg = { .msg_iov = &iov, .msg_iovlen = 1,
        .msg_control = control.bytes,
        .msg_controllen = CMSG_SPACE(sizeof(int) * count) };
    struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
    ssize_t sent;

    if (!path) {
        return true;
    }
    if (!*path || strlen(path) >= sizeof(address.sun_path)) {
        error_setg(errp, "P6 memory-export-socket/session-socket path "
                   "is empty or too long");
        return false;
    }
    pstrcpy(address.sun_path, sizeof(address.sun_path),
            path);
    fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) {
        error_setg_errno(errp, errno, "P6 memory export socket");
        return false;
    }
    if (connect(fd, (struct sockaddr *)&address, sizeof(address))) {
        error_setg_errno(errp, errno, "P6 memory export connect");
        close(fd);
        return false;
    }
    memcpy(packet, card->session_socket ? "ZCP6SES1" : "ZCP6MEM1", 8);
    stl_le_p(packet + 8, 1);
    stl_le_p(packet + 12, card->card_id);
    stl_le_p(packet + 16, card->epoch);
    stl_le_p(packet + 20, card->chip_num);
    stl_le_p(packet + 24, card->die_num);
    stl_le_p(packet + 28, count);
    for (unsigned i = 0; i < count; i++) {
        P6Memory *mem = i ? &card->ddr1[i - 1] : &card->ddr0;
        uint64_t base = i ? P6_DDR1_BASE | P6_GLOBAL |
                           ((uint64_t)(i - 1) << 40) : P6_DDR0_BASE;

        stq_le_p(packet + 32 + i * 16, base);
        stq_le_p(packet + 40 + i * 16, mem->size);
        fds[i] = mem->fd;
    }
    cmsg->cmsg_level = SOL_SOCKET;
    cmsg->cmsg_type = SCM_RIGHTS;
    cmsg->cmsg_len = CMSG_LEN(count * sizeof(int));
    memcpy(CMSG_DATA(cmsg), fds, count * sizeof(int));
    do {
        sent = sendmsg(fd, &msg, MSG_NOSIGNAL | MSG_DONTWAIT);
    } while (sent < 0 && errno == EINTR);
    if (sent != iov.iov_len) {
        error_setg_errno(errp, sent < 0 ? errno : EIO,
                         "P6 memory export send");
        close(fd);
        return false;
    }
    if (card->session_socket) {
        card->session_fd = fd;
        card->session_state = P6_SESSION_STARTING;
        card->session_error = card->session_exit = card->ping_sequence = 0;
        card->ping_pending = false;
        card->session_deadline = qemu_clock_get_ms(QEMU_CLOCK_REALTIME) +
                                 card->session_timeout_ms;
        card->startup_deadline = card->session_deadline;
        card->ping_at = 0;
        timer_mod(card->session_timer,
                  qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 10);
    } else {
        close(fd);
    }
    return true;
}

/* Allocate all replacements before retiring any backing of the old epoch. */
static bool p6_fresh_memory(ZCP6Card *card, Error **errp)
{
    P6Memory fresh[1 + P6_DIES] = { 0 };
    unsigned count = 1 + card->chip_num * card->die_num;

    for (unsigned i = 0; i < ARRAY_SIZE(fresh); i++) {
        fresh[i].fd = -1;
    }
    for (unsigned i = 0; i < count; i++) {
        g_autofree char *name = g_strdup_printf("zc-p6-card%u-epoch%u-ddr%u",
                                               card->card_id, card->epoch, i);
        if (!p6_memory_init(&fresh[i], name,
                            i ? P6_DDR1_SIZE : P6_DDR0_SIZE, errp)) {
            for (unsigned j = 0; j < count; j++) {
                p6_memory_clear(&fresh[j]);
            }
            return false;
        }
    }
    p6_memory_clear(&card->ddr0);
    card->ddr0 = fresh[0];
    for (unsigned i = 1; i < count; i++) {
        p6_memory_clear(&card->ddr1[i - 1]);
        card->ddr1[i - 1] = fresh[i];
    }
    if (card->task_queue) {
        uint8_t *p = card->ddr0.data + P6T_BASE - P6_DDR0_BASE;
        uint64_t limit = card->task_max_bytes ? card->task_max_bytes :
                         P6T_FORMAT_MAX_BYTES;

        stl_le_p(p + P6T_OFF_MAGIC, P6T_MAGIC);
        stl_le_p(p + P6T_OFF_VERSION, P6T_VERSION);
        stl_le_p(p + P6T_OFF_MAX_BYTES, MIN(limit, P6T_COMPAT_MAX_BYTES));
        stq_le_p(p + P6T_OFF_MAX_BYTES64, limit);
        stl_le_p(p + P6T_OFF_CARD, card->card_id);
        stl_le_p(p + P6T_OFF_EPOCH, card->epoch);
        stl_le_p(p + P6T_OFF_CAPACITY, card->chip_num * card->die_num * 6);
    }
    if (card->pcie_p2p) {
        uint8_t *p = card->ddr0.data + P6_PROXY_OFFSET;

        stl_le_p(p, P6_PROXY_MAGIC);
        stl_le_p(p + 8, card->epoch);
    }
    p6p_set(card->ddr0.data + P6P_OFFSET, 0, P6P_MAGIC);
    p6p_set(card->ddr0.data + P6P_OFFSET, 4, card->epoch);
    for (unsigned chip = 0; chip < card->chip_num; chip++) {
        unsigned ep = chip ? card->chip1_ep : card->chip0_ep;
        p6p_set(card->ddr0.data + P6P_OFFSET, 8 + chip * 4, card->chip_num == 1 ? 3 : 1U << ep);
    }
    return true;
}

static void p6_card_realize(DeviceState *dev, Error **errp)
{
    ZCP6Card *card = ZC_SIM_CARD(dev);

    if ((card->chip_num != 1 && card->chip_num != 2) || card->die_num != 4 ||
        (card->pcie_gen != 4 && card->pcie_gen != 5)) {
        error_setg(errp, "P6 requires chip-num=1 or 2, die-num=4, "
                   "pcie-gen=4 or 5");
        return;
    }
    if (!card->test_memory_only) {
        error_setg(errp, "P6 model integration is not available; "
                   "test-memory-only=on is required for memory/DMA experiments");
        return;
    }
    if ((card->session_socket && card->memory_export_socket) ||
        card->session_timeout_ms < 100 || card->session_timeout_ms > 60000) {
        error_setg(errp, "P6 export/session sockets are mutually exclusive; "
                   "session-timeout-ms must be 100..60000");
        return;
    }
    if (card->task_queue && !card->session_socket) {
        error_setg(errp, "P6 task-queue=on requires session-socket");
        return;
    }
    if (card->firmware_pcie && (!card->pcie_p2p || card->task_queue)) {
        error_setg(errp, "P6 firmware-pcie=on requires pcie-p2p=on and "
                   "task-queue=off");
        return;
    }
    if (card->pcie_p2p && (!card->session_socket ||
                         (!card->task_queue && !card->firmware_pcie))) {
        error_setg(errp, "P6 pcie-p2p=on requires session and either "
                   "task-queue=on or firmware-pcie=on");
        return;
    }
    if (card->task_timeout_ms < 100 || card->task_timeout_ms > 300000) {
        error_setg(errp, "P6 task-timeout-ms must be 100..300000");
        return;
    }
    if (card->task_max_bytes > P6T_FORMAT_MAX_BYTES ||
        card->task_max_bytes % 32) {
        error_setg(errp, "P6 task-max-bytes must be 0 or 32..17179869152, "
                   "aligned to 32");
        return;
    }
    if (card->chip0_ep > 1 || card->chip1_ep > 1) {
        error_setg(errp, "P6 chip0-ep/chip1-ep must be 0 or 1 (exit die0)");
        return;
    }
    for (GSList *it = p6_cards; it; it = it->next) {
        ZCP6Card *other = it->data;
        if (other->card_id == card->card_id) {
            error_setg(errp, "P6 card-id must be unique across physical cards");
            return;
        }
    }
    card->epoch = 1;
    if (!p6_fresh_memory(card, errp)) {
        return;
    }
    if (card->session_socket) {
        card->session_timer = timer_new_ms(QEMU_CLOCK_REALTIME,
                                           p6_session_tick, card);
    }
    if (card->task_queue) {
        card->task_timer = timer_new_ms(QEMU_CLOCK_REALTIME,
                                       p6_task_tick, card);
        timer_mod(card->task_timer,
                  qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 10);
    }
    if (!p6_export_memory(card, errp)) {
        p6_memory_clear(&card->ddr0);
        for (unsigned i = 0; i < P6_DIES; i++) {
            p6_memory_clear(&card->ddr1[i]);
        }
        return;
    }
    p6_cards = g_slist_prepend(p6_cards, card);
    card->hardware_timer = timer_new_ms(QEMU_CLOCK_REALTIME,
                                        p6_hardware_tick, card);
    timer_mod(card->hardware_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1);
    if (card->pcie_p2p) {
        card->proxy_timer = timer_new_ms(QEMU_CLOCK_REALTIME,
                                        p6_proxy_tick, card);
        timer_mod(card->proxy_timer,
                  qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1);
    }
    card->boot_reset_pending = true;
    /* Busless cards are not reached by the machine's normal bus reset walk. */
    qemu_register_resettable(OBJECT(card));
}

static void p6_card_unrealize(DeviceState *dev)
{
    qemu_unregister_resettable(OBJECT(dev));
}

static void p6_card_init(Object *obj)
{
    ZCP6Card *card = ZC_SIM_CARD(obj);

    card->ddr0.fd = -1;
    card->session_fd = -1;
    for (unsigned i = 0; i < P6_DIES; i++) {
        card->ddr1[i].fd = -1;
    }
}

static void p6_card_finalize(Object *obj)
{
    ZCP6Card *card = ZC_SIM_CARD(obj);

    p6_cards = g_slist_remove(p6_cards, card);
    if (card->session_timer) {
        timer_free(card->session_timer);
    }
    if (card->task_timer) {
        timer_free(card->task_timer);
    }
    if (card->proxy_timer) {
        timer_free(card->proxy_timer);
    }
    if (card->hardware_timer) {
        timer_free(card->hardware_timer);
    }
    if (card->session_fd >= 0) {
        close(card->session_fd);
    }
    p6_memory_clear(&card->ddr0);
    for (unsigned i = 0; i < P6_DIES; i++) {
        p6_memory_clear(&card->ddr1[i]);
    }
}

static void p6_dma_finish(ZCP6EP *ep, uint32_t status)
{
    ep->busy = false;
    ep->status = status;
    timer_del(ep->timer);
    /* Completion belongs to the submitting function, including masked IRQs. */
    msix_notify(&ep->parent_obj, 0);
}

/* Both producer and consumer publish state only after the descriptor data. */
static uint8_t *p6_task_mem(ZCP6Card *card)
{
    return card->ddr0.data + (P6T_BASE - P6_DDR0_BASE);
}

static uint32_t p6_task_acquire(uint8_t *desc, unsigned offset)
{
    return le32_to_cpu(qatomic_load_acquire((uint32_t *)(desc + offset)));
}

static void p6_task_publish(uint8_t *desc, unsigned offset, uint32_t value)
{
    qatomic_store_release((uint32_t *)(desc + offset), cpu_to_le32(value));
}

static bool p6_task_ready(ZCP6Card *card)
{
    uint8_t *desc;

    if (!card->task_queue || card->session_state != P6_SESSION_RUNNING) {
        return false;
    }
    desc = p6_task_mem(card);
    return p6_task_acquire(desc, P6T_OFF_READY) == P6T_READY &&
           ldl_le_p(desc + P6T_OFF_MAGIC) == P6T_MAGIC &&
           ldl_le_p(desc + P6T_OFF_VERSION) == P6T_VERSION &&
           ldl_le_p(desc + P6T_OFF_CARD) == card->card_id &&
           ldl_le_p(desc + P6T_OFF_EPOCH) == card->epoch &&
           ldl_le_p(desc + P6T_OFF_CAPACITY) == card->chip_num * 24;
}

/* Older firmware has no capability word and retains its 16-KiB ceiling. */
static uint64_t p6_task_limit(ZCP6Card *card)
{
    uint8_t *desc;
    uint64_t firmware, limit;

    if (!p6_task_ready(card)) {
        return 0;
    }
    desc = p6_task_mem(card);
    firmware = ldq_le_p(desc + P6T_OFF_FW_MAX_BYTES64);
    if (!firmware) {
        firmware = ldl_le_p(desc + P6T_OFF_FW_MAX_BYTES);
    }
    if (!firmware) {
        firmware = P6T_LEGACY_MAX_BYTES;
    }
    limit = MIN(firmware, P6T_FORMAT_MAX_BYTES);
    return card->task_max_bytes ? MIN(card->task_max_bytes, limit) : limit;
}

static void p6_task_complete(ZCP6Card *card, const P6Task *task,
                             uint32_t status, uint32_t exit_code)
{
    ZCP6EP *ep = card->ep[task->ep_id];

    /* FLR discards this function's old work, never the sibling's work. */
    if (!ep || ep->epoch != task->ep_epoch || card->epoch != task->card_epoch) {
        return;
    }
    assert(!ep->task_completed);
    ep->task_result = *task;
    ep->task_result.status = status;
    ep->task_result.exit_code = exit_code;
    ep->task_completed = true;
    msix_notify(&ep->parent_obj, 0);
}

static void p6_tasks_fail(ZCP6Card *card, uint32_t reason)
{
    if (!card->task_queue) {
        return;
    }
    if (card->task_active) {
        p6_task_complete(card, &card->active_task, P6T_FAILED, reason);
        card->task_active = false;
    }
    for (unsigned i = 0; i < 2; i++) {
        ZCP6EP *ep = card->ep[i];

        if (ep && ep->task_queued) {
            p6_task_complete(card, &ep->task_pending, P6T_FAILED, reason);
            ep->task_queued = false;
        }
    }
}

static bool p6_task_owned(ZCP6EP *ep)
{
    const P6Task *task = &ep->card->active_task;

    return ep->card->task_active && task->ep_id == ep->ep_id &&
           task->ep_epoch == ep->epoch;
}

static void p6_task_tick(void *opaque)
{
    ZCP6Card *card = opaque;
    uint8_t *desc = p6_task_mem(card);

    if (card->session_state != P6_SESSION_RUNNING) {
        goto out;
    }
    if (card->task_active) {
        uint32_t state = p6_task_acquire(desc, P6T_OFF_STATE);
        const P6Task *task = &card->active_task;

        if (state == P6T_DONE || state == P6T_FAILED) {
            if (!p6_task_ready(card) ||
                ldl_le_p(desc + P6T_OFF_SEQUENCE) != task->sequence ||
                ldl_le_p(desc + P6T_OFF_EP) != task->ep_id ||
                ldl_le_p(desc + P6T_OFF_EP_EPOCH) != task->ep_epoch ||
                ldl_le_p(desc + P6T_OFF_ID) != task->id ||
                ldl_le_p(desc + P6T_OFF_OPCODE) != task->opcode ||
                ldq_le_p(desc + P6T_OFF_MASK) != task->mask ||
                ldq_le_p(desc + P6T_OFF_SOURCE) != task->source ||
                ldq_le_p(desc + P6T_OFF_DEST) != task->dest ||
                ldl_le_p(desc + P6T_OFF_WORDS) != task->words ||
                ldl_le_p(desc + P6T_OFF_SEED) != task->seed ||
                ldq_le_p(desc + P6T_OFF_GATE) != task->gate ||
                (state == P6T_DONE && ldl_le_p(desc + P6T_OFF_EXIT))) {
                p6_session_fail(card, 7);
                goto out;
            }
            p6_task_complete(card, task, state,
                             ldl_le_p(desc + P6T_OFF_EXIT));
            card->task_active = false;
            p6_task_publish(desc, P6T_OFF_STATE, P6T_IDLE);
        } else if (state != P6T_SUBMITTED && state != P6T_RUNNING) {
            p6_session_fail(card, 7);
            goto out;
        } else {
            int64_t now = qemu_clock_get_ms(QEMU_CLOCK_REALTIME);

            if (state == P6T_RUNNING && task->opcode == P6T_DMA_CP &&
                ldq_le_p(desc + P6T_OFF_FW_MAX_BYTES64)) {
                uint64_t progress = 0;

                for (unsigned i = 0; i < card->chip_num * 24; i++) {
                    progress += ldq_le_p(desc + P6T_OFF_CP_SLOTS64 + i * 8);
                }
                if (progress > (uint64_t)task->words * 4 ||
                    progress < card->task_progress) {
                    p6_session_fail(card, 7);
                    goto out;
                }
                if (progress > card->task_progress) {
                    card->task_progress = progress;
                    card->task_deadline = now + card->task_timeout_ms;
                }
            }
            if (now >= card->task_deadline) {
                p6_session_fail(card, 8);
                goto out;
            }
        }
    }
    if (!card->task_active && p6_task_ready(card)) {
        for (unsigned n = 0; n < 2; n++) {
            unsigned i = (card->task_next_ep + n) % 2;
            ZCP6EP *ep = card->ep[i];
            P6Task *task;

            if (!ep || !ep->task_queued) {
                continue;
            }
            task = &ep->task_pending;
            card->active_task = *task;
            card->task_active = true;
            card->task_progress = 0;
            memset(desc + P6T_OFF_CP_SLOTS64, 0, card->chip_num * 24 * 8);
            card->task_deadline = qemu_clock_get_ms(QEMU_CLOCK_REALTIME) +
                                  card->task_timeout_ms;
            ep->task_queued = false;
            card->task_next_ep = 1 - i;
            stl_le_p(desc + P6T_OFF_SEQUENCE, task->sequence);
            stl_le_p(desc + P6T_OFF_EP, task->ep_id);
            stl_le_p(desc + P6T_OFF_EP_EPOCH, task->ep_epoch);
            stl_le_p(desc + P6T_OFF_ID, task->id);
            stl_le_p(desc + P6T_OFF_OPCODE, task->opcode);
            stq_le_p(desc + P6T_OFF_MASK, task->mask);
            stq_le_p(desc + P6T_OFF_SOURCE, task->source);
            stq_le_p(desc + P6T_OFF_DEST, task->dest);
            stl_le_p(desc + P6T_OFF_WORDS, task->words);
            stl_le_p(desc + P6T_OFF_SEED, task->seed);
            stq_le_p(desc + P6T_OFF_GATE, task->gate);
            stl_le_p(desc + P6T_OFF_EXIT, 0);
            p6_task_publish(desc, P6T_OFF_STATE, P6T_SUBMITTED);
            break;
        }
    }
out:
    timer_mod(card->task_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 10);
}

static bool p6_task_buffer(ZCP6Card *card, uint64_t addr, uint64_t len)
{
    uint64_t local = addr & (P6_GLOBAL - 1);

    return (addr & P6_GLOBAL) && p6_local(card, addr, len) &&
           (local + len <= P6_DDR1_BASE + P6T_STACK_LOW ||
            local >= P6_DDR1_BASE + P6T_STACK_TOP);
}

static void p6_task_submit(ZCP6EP *ep)
{
    ZCP6Card *card = ep->card;
    uint64_t valid = (UINT64_C(1) << (card->chip_num * 24)) - 1;
    P6Task task = ep->task_stage;
    uint64_t bytes = (uint64_t)task.words * 4;

    if (!p6_task_ready(card)) {
        ep->task_error = 1;
    } else if (ep->task_queued || ep->task_completed || p6_task_owned(ep)) {
        ep->task_error = 2;
    } else if (ep->task_sequence == UINT32_MAX) {
        ep->task_error = 4;
    } else if ((task.opcode != P6T_XOR32 && task.opcode != P6T_DMA_CP) ||
               !task.mask || (task.mask & ~valid) ||
               (task.opcode == P6T_DMA_CP &&
                ((task.mask & ~P6T_NPU_MASK) || task.seed ||
                 ((task.source | task.dest | bytes) & 31))) ||
               !task.words || bytes > p6_task_limit(card) ||
               (task.opcode == P6T_XOR32 && bytes > P6T_LEGACY_MAX_BYTES) ||
               (task.source | task.dest | task.gate) & 3 ||
               !p6_task_operand(card, &task, task.source, bytes) ||
               !p6_task_operand(card, &task, task.dest, bytes) ||
               (task.source != task.dest && task.source < task.dest + bytes &&
                task.dest < task.source + bytes) ||
               (task.gate && !p6_task_buffer(card, task.gate, 4))) {
        ep->task_error = 3;
    } else {
        task.sequence = ++ep->task_sequence;
        task.ep_id = ep->ep_id;
        task.ep_epoch = ep->epoch;
        task.card_epoch = card->epoch;
        task.status = P6T_SUBMITTED;
        task.exit_code = 0;
        task.route_signature = p6_route_signature();
        ep->task_pending = task;
        ep->task_queued = true;
    }
}

static void p6_task_ack(ZCP6EP *ep, uint32_t sequence)
{
    if (!ep->task_completed || sequence != ep->task_result.sequence) {
        ep->task_error = 5;
        return;
    }
    ep->task_completed = false;
    memset(&ep->task_result, 0, sizeof(ep->task_result));
}

static uint32_t p6_task_reg_read(ZCP6EP *ep, hwaddr addr)
{
    const P6Task *stage = &ep->task_stage;
    const P6Task *result = &ep->task_result;

    if (!ep->card->task_queue) {
        return 0;
    }
    switch (addr) {
    case 0x400: return P6T_MAGIC;
    case 0x404: return P6T_VERSION;
    case 0x408: return p6_task_ready(ep->card);
    case 0x40c: return ep->task_error;
    case 0x410: return stage->id;
    case 0x414: return stage->opcode;
    case 0x418: return stage->mask;
    case 0x41c: return stage->mask >> 32;
    case 0x420: return stage->source;
    case 0x424: return stage->source >> 32;
    case 0x428: return stage->dest;
    case 0x42c: return stage->dest >> 32;
    case 0x430: return stage->words;
    case 0x434: return stage->seed;
    case 0x438: return stage->gate;
    case 0x43c: return stage->gate >> 32;
    case 0x444: return !(ep->task_queued || ep->task_completed ||
                         p6_task_owned(ep));
    case 0x448: return ep->task_queued;
    case 0x44c: return ep->task_completed;
    case 0x450: return result->id;
    case 0x454: return result->status;
    case 0x458: return result->exit_code;
    case 0x45c: return result->card_epoch;
    case 0x460: return result->ep_epoch;
    case 0x464: return result->sequence;
    case 0x468: return result->mask;
    case 0x46c: return result->mask >> 32;
    case 0x474: return p6_task_owned(ep);
    case 0x478: return ep->task_sequence;
    case 0x47c: return MIN(p6_task_limit(ep->card), P6T_COMPAT_MAX_BYTES);
    case 0x480: return p6_task_limit(ep->card);
    case 0x484: return p6_task_limit(ep->card) >> 32;
    case 0x488: return ep->card->task_progress;
    case 0x48c: return ep->card->task_progress >> 32;
    default: return 0;
    }
}

static void p6_task_reg_write(ZCP6EP *ep, hwaddr addr, uint32_t value)
{
    P6Task *stage = &ep->task_stage;
    uint64_t *pair;

    if (!ep->card->task_queue) {
        ep->error = 1;
        return;
    }
    switch (addr) {
    case 0x40c:
        if (!value) {
            ep->task_error = 0;
            return;
        }
        break;
    case 0x410:
        stage->id = value;
        return;
    case 0x414:
        stage->opcode = value;
        return;
    case 0x430:
        stage->words = value;
        return;
    case 0x434:
        stage->seed = value;
        return;
    case 0x440:
        if (value == 1) {
            p6_task_submit(ep);
            return;
        }
        break;
    case 0x470:
        p6_task_ack(ep, value);
        return;
    case 0x418:
    case 0x41c:
        pair = &stage->mask;
        goto split;
    case 0x420:
    case 0x424:
        pair = &stage->source;
        goto split;
    case 0x428:
    case 0x42c:
        pair = &stage->dest;
        goto split;
    case 0x438:
    case 0x43c:
        pair = &stage->gate;
        goto split;
    default:
        break;
    }
    ep->task_error = 3;
    return;
split:
    if (addr & 4) {
        *pair = (*pair & UINT32_MAX) | ((uint64_t)value << 32);
    } else {
        *pair = (*pair & ~UINT64_C(0xffffffff)) | value;
    }
}

static bool p6_data_available(ZCP6Card *card)
{
    return !card->session_socket ||
           card->session_state == P6_SESSION_RUNNING ||
           card->session_state == P6_SESSION_EXITED;
}

static void p6_session_fail(ZCP6Card *card, uint32_t reason)
{
    p6_tasks_fail(card, reason);
    card->session_state = P6_SESSION_FAILED;
    card->session_error = reason;
    if (card->session_fd >= 0) {
        close(card->session_fd);
        card->session_fd = -1;
    }
    timer_del(card->session_timer);
    for (unsigned i = 0; i < 2; i++) {
        ZCP6EP *ep = card->ep[i];

        if (ep) {
            p6_hdma_cancel(ep);
            ep->window_enabled = false;
            if (ep->busy) {
                p6_dma_finish(ep, 3);
            }
        }
    }
}

/* Bounded, non-blocking socket work; never wait for Spike under the BQL. */
static void p6_session_tick(void *opaque)
{
    ZCP6Card *card = opaque;
    int64_t now = qemu_clock_get_ms(QEMU_CLOCK_REALTIME);

    for (unsigned n = 0; n < 16; n++) {
        uint8_t packet[32];
        union {
            struct cmsghdr align;
            char bytes[CMSG_SPACE(16 * sizeof(int))];
        } control = { 0 };
        struct iovec iov = { .iov_base = packet, .iov_len = sizeof(packet) };
        struct msghdr msg = { .msg_iov = &iov, .msg_iovlen = 1,
            .msg_control = control.bytes, .msg_controllen = sizeof(control) };
        ssize_t length = recvmsg(card->session_fd, &msg,
                                 MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
        bool ancillary = false;
        uint32_t type, sequence, detail;

        if (length < 0 && (errno == EAGAIN || errno == EINTR)) {
            break;
        }
        for (struct cmsghdr *c = CMSG_FIRSTHDR(&msg); length >= 0 && c;
             c = CMSG_NXTHDR(&msg, c)) {
            ancillary = true;
            if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS) {
                size_t count = (c->cmsg_len - CMSG_LEN(0)) / sizeof(int);

                for (size_t i = 0; i < count; i++) {
                    int fd;

                    memcpy(&fd, (char *)CMSG_DATA(c) + i * sizeof(int),
                           sizeof(fd));
                    close(fd);
                }
            }
        }
        if (length != sizeof(packet) || ancillary ||
            (msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) ||
            memcmp(packet, "ZCP6CTL1", 8) ||
            ldl_le_p(packet + 12) != card->card_id ||
            ldl_le_p(packet + 16) != card->epoch || ldl_le_p(packet + 28)) {
            p6_session_fail(card, length == 0 ? 1 : 2);
            return;
        }
        type = ldl_le_p(packet + 8);
        sequence = ldl_le_p(packet + 20);
        detail = ldl_le_p(packet + 24);
        if (type == P6_CTL_READY && !sequence && !detail &&
            card->session_state == P6_SESSION_STARTING) {
            card->session_state = P6_SESSION_RUNNING;
        } else if (type == P6_CTL_PONG && !detail && card->ping_pending &&
                   sequence == card->ping_sequence) {
            card->ping_pending = false;
        } else if (type == P6_CTL_EXIT && !sequence &&
                   card->session_state == P6_SESSION_RUNNING && !detail) {
            card->session_exit = detail;
            card->session_state = P6_SESSION_EXITED;
            p6_tasks_fail(card, 9);
            close(card->session_fd);
            card->session_fd = -1;
            return;
        } else {
            card->session_exit = detail;
            p6_session_fail(card, type == P6_CTL_ERROR ? 3 : 2);
            return;
        }
        card->session_deadline = now + card->session_timeout_ms;
    }
    if (now >= card->session_deadline ||
        (card->session_state == P6_SESSION_STARTING &&
         now >= card->startup_deadline)) {
        p6_session_fail(card, 4);
        return;
    }
    if (!card->ping_pending && now >= card->ping_at) {
        uint8_t packet[32] = { 0 };

        memcpy(packet, "ZCP6CTL1", 8);
        stl_le_p(packet + 8, P6_CTL_PING);
        stl_le_p(packet + 12, card->card_id);
        stl_le_p(packet + 16, card->epoch);
        stl_le_p(packet + 20, ++card->ping_sequence);
        if (send(card->session_fd, packet, sizeof(packet),
                 MSG_DONTWAIT | MSG_NOSIGNAL) != sizeof(packet)) {
            p6_session_fail(card, 1);
            return;
        }
        card->ping_pending = true;
        card->ping_at = now + 100;
    }
    timer_mod(card->session_timer, now + 10);
}

static void p6_dma_tick(void *opaque)
{
    ZCP6EP *ep = opaque;
    PCIDevice *dev = &ep->parent_obj;
    uint64_t host = ep->dma_host_iova + ep->completed;
    uint32_t len = MIN(ep->dma_length - ep->completed,
                       P6_DMA_CHUNK - (host & (P6_DMA_CHUNK - 1)));
    uint8_t *local;
    MemTxAttrs attrs = { .memory = true };

    if (!ep->busy) {
        return;
    }
    if (!p6_data_available(ep->card) ||
        ep->dma_card_epoch != ep->card->epoch ||
        !(pci_get_word(dev->config + PCI_COMMAND) & PCI_COMMAND_MASTER)) {
        p6_dma_finish(ep, 3);
        return;
    }
    local = p6_local(ep->card, ep->dma_device_addr + ep->completed, len);
    bool accepted = local && pci_dma_rw(dev, host, local, len,
                           ep->dma_command == 1 ? DMA_DIRECTION_TO_DEVICE :
                                                  DMA_DIRECTION_FROM_DEVICE,
                           attrs) == MEMTX_OK;
    P6RouteTrace trace = { .pci = host, .pci_valid = true,
                           .stage = local ? "host_dma_as" : "local_operand" };
    p6_access_trace(ep->card, ep, "experimental_dma", "host_iova", host,
                    ep->dma_device_addr + ep->completed, len,
                    ep->dma_command != 1, -1, &trace, local, accepted);
    if (!accepted) {
        p6_dma_finish(ep, 3);
        return;
    }
    ep->completed += len;
    if (ep->completed == ep->dma_length) {
        p6_dma_finish(ep, 2);
    } else {
        timer_mod(ep->timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 1);
    }
}

static void p6_dma_start(ZCP6EP *ep, uint32_t command)
{
    if (ep->busy) {
        ep->error = 2;
        return;
    }
    ep->completed = 0;
    if (!p6_data_available(ep->card) ||
        (command != 1 && command != 2) || !ep->length ||
        !p6_local(ep->card, ep->device_addr, ep->length) ||
        ep->host_iova > UINT64_MAX - (ep->length - 1)) {
        p6_dma_finish(ep, 3);
        return;
    }
    ep->dma_device_addr = ep->device_addr;
    ep->dma_host_iova = ep->host_iova;
    ep->dma_length = ep->length;
    ep->dma_command = command;
    ep->dma_card_epoch = ep->card->epoch;
    ep->command = command;
    ep->status = 1;
    ep->busy = true;
    timer_mod(ep->timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 1);
}

static uint64_t p6_reg_read_impl(void *opaque, hwaddr addr, unsigned size)
{
    ZCP6EP *ep = opaque;

    if (addr >= 0x380000 && addr < 0x381000) {
        return p6_hdma_read(ep, addr);
    }

    if (addr >= 0x400 && addr < 0x490) {
        return p6_task_reg_read(ep, addr);
    }
    if (addr >= 0x300000 && addr < 0x304000) {
        uint32_t *r = p6_atu_reg(ep, addr);

        return r ? *r : 0;
    }
    if (addr >= 0x500 && addr < 0x560) {
        return p6_route_reg(ep, addr);
    }
    switch (addr) {
    case 0x00: return 0x5a435036;
    case 0x04: return 6;
    /* Bit 1 remains reserved for the full task protocol, not this probe. */
    case 0x08: return p6_data_available(ep->card) |
                     ((ep->card->session_state == P6_SESSION_RUNNING) << 2);
    case 0x0c: return ep->error;
    case 0x10: return ep->card->card_id;
    case 0x14: return ep->ep_id;
    case 0x18: return ep->card->chip_num * ep->card->die_num;
    case 0x1c: return ep->card->epoch;
    case 0x20: return ep->epoch;
    case 0x24: return ep->card->session_state;
    case 0x2c: return ep->card->session_error;
    case 0x30: return ep->card->session_exit;
    case 0x40: return (uint32_t)ep->window;
    case 0x44: return ep->window >> 32;
    case 0x48: return ep->window_enabled;
    case 0x100: return (uint32_t)ep->device_addr;
    case 0x104: return ep->device_addr >> 32;
    case 0x108: return (uint32_t)ep->host_iova;
    case 0x10c: return ep->host_iova >> 32;
    case 0x110: return ep->length;
    case 0x114: return ep->command;
    case 0x118: return ep->request_id;
    case 0x11c: return ep->status;
    case 0x120: return ep->completed;
    default: return 0;
    }
}

static void p6_reg_write_impl(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    ZCP6EP *ep = opaque;
    uint32_t value = val;

    if (addr >= 0x380000 && addr < 0x381000) {
        p6_hdma_write(ep, addr, value);
        return;
    }

    if (addr >= 0x400 && addr < 0x490) {
        p6_task_reg_write(ep, addr, value);
        return;
    }
    if (addr >= 0x300000 && addr < 0x304000) {
        uint32_t *r = p6_atu_reg(ep, addr);

        if (r) {
            if (*r != value) {
                p6_hdma_cancel(ep);
                ep->route_generation++;
            }
            *r = value;
        } else {
            ep->error = 1;
        }
        return;
    }
    if (ep->busy && addr >= 0x100 && addr <= 0x120) {
        ep->error = 2;
        return;
    }
    switch (addr) {
    case 0x28:
        if (value == 1 && ep->card->session_socket) {
            p6_session_restart(ep->card);
        } else {
            ep->error = 1;
        }
        break;
    case 0x0c:
        if (!value) {
            ep->error = 0;
        }
        break;
    case 0x40:
        ep->window = (ep->window & 0xffffffff00000000ULL) | value;
        break;
    case 0x44:
        ep->window = (ep->window & 0xffffffffULL) | ((uint64_t)value << 32);
        break;
    case 0x48:
        ep->window_enabled = value == 1;
        if (value > 1) {
            ep->error = 1;
        }
        break;
    case 0x100:
        ep->device_addr = (ep->device_addr & 0xffffffff00000000ULL) | value;
        break;
    case 0x104:
        ep->device_addr = (ep->device_addr & 0xffffffffULL) |
                          ((uint64_t)value << 32);
        break;
    case 0x108:
        ep->host_iova = (ep->host_iova & 0xffffffff00000000ULL) | value;
        break;
    case 0x10c:
        ep->host_iova = (ep->host_iova & 0xffffffffULL) |
                        ((uint64_t)value << 32);
        break;
    case 0x110:
        ep->length = value;
        break;
    case 0x114:
        p6_dma_start(ep, value);
        break;
    case 0x118:
        ep->request_id = value;
        break;
    case 0x11c:
        if (!value) {
            ep->status = 0;
        }
        break;
    default:
        ep->error = 1;
        break;
    }
}

static uint64_t p6_reg_read(void *opaque, hwaddr addr, unsigned size)
{
    ZCP6EP *ep = opaque;
    uint64_t value = p6_reg_read_impl(opaque, addr, size);
    p6_bar_trace(ep, 0, addr, size, value, false, 0, false, true, "register");
    return value;
}

static void p6_reg_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    ZCP6EP *ep = opaque;
    p6_reg_write_impl(opaque, addr, value, size);
    p6_bar_trace(ep, 0, addr, size, value, true, 0, false, true, "register");
}

static uint8_t *p6_window_ptr(ZCP6EP *ep, hwaddr addr, unsigned size)
{
    uint8_t *ptr = NULL;

    if (p6_data_available(ep->card) && ep->window_enabled &&
        ep->window <= UINT64_MAX - addr) {
        ptr = p6_local(ep->card, ep->window + addr, size);
    }
    if (!ptr) {
        ep->error = 1;
    }
    return ptr;
}

static uint64_t p6_window_read(void *opaque, hwaddr addr, unsigned size)
{
    ZCP6EP *ep = opaque;
    uint64_t syspa = 0;
    uint32_t value = UINT32_MAX;
    int match = p6_inbound_translate(ep, 2, addr, size, &syspa);
    bool accepted;

    if (match) {
        uint8_t bytes[4];
        accepted = match == 1 && p6_data_available(ep->card) &&
                   p6_card_access(ep->card, syspa, size, bytes, false);
        if (accepted) {
            value = ldl_le_p(bytes);
        } else {
            ep->error = 1;
        }
    } else {
        uint8_t *ptr = p6_window_ptr(ep, addr, size);
        accepted = ptr != NULL;
        if (accepted) {
            syspa = ep->window + addr;
            value = ldl_le_p(ptr);
        }
    }
    p6_bar_trace(ep, 2, addr, size, value, false, syspa,
                  match == 1 || accepted, accepted, match ? "inbound_atu" : "window");
    return value;
}

static void p6_window_write(void *opaque, hwaddr addr, uint64_t value,
                            unsigned size)
{
    ZCP6EP *ep = opaque;
    uint64_t syspa = 0;
    int match = p6_inbound_translate(ep, 2, addr, size, &syspa);
    bool accepted;

    if (match) {
        uint8_t bytes[4];
        stl_le_p(bytes, value);
        accepted = match == 1 && p6_data_available(ep->card) &&
                   p6_card_access(ep->card, syspa, size, bytes, true);
        if (!accepted) {
            ep->error = 1;
        }
    } else {
        uint8_t *ptr = p6_window_ptr(ep, addr, size);
        accepted = ptr != NULL;
        if (accepted) {
            syspa = ep->window + addr;
            stl_le_p(ptr, value);
        }
    }
    p6_bar_trace(ep, 2, addr, size, value, true, syspa,
                  match == 1 || accepted, accepted, match ? "inbound_atu" : "window");
}

#define P6_OPS(readfn, writefn) { .read = readfn, .write = writefn, \
    .endianness = DEVICE_LITTLE_ENDIAN, \
    .valid = { .min_access_size = 4, .max_access_size = 4, \
               .unaligned = false }, \
    .impl = { .min_access_size = 4, .max_access_size = 4 } }
static const MemoryRegionOps p6_regs = P6_OPS(p6_reg_read, p6_reg_write);
static const MemoryRegionOps p6_window =
    P6_OPS(p6_window_read, p6_window_write);
static const MemoryRegionOps p6_peer_window =
    P6_OPS(p6_peer_read, p6_peer_write);

static void p6_ep_reset(DeviceState *dev)
{
    ZCP6EP *ep = ZC_PCIE_P6(dev);

    timer_del(ep->timer);
    timer_del(ep->hdma_timer);
    memset(ep->hdma, 0, sizeof(ep->hdma));
    p6_hdma_irq(ep);
    ep->busy = false;
    ep->window_enabled = false;
    ep->window = 0;
    ep->device_addr = ep->host_iova = 0;
    ep->length = ep->command = ep->request_id = ep->status = ep->completed = 0;
    ep->error = 0;
    memset(ep->outbound, 0, sizeof(ep->outbound));
    memset(ep->inbound, 0, sizeof(ep->inbound));
    ep->p2p_requests = ep->p2p_bytes = ep->p2p_errors = 0;
    ep->last_syspa = ep->last_noc = ep->last_pcie = ep->last_target = 0;
    memset(&ep->task_stage, 0, sizeof(ep->task_stage));
    memset(&ep->task_pending, 0, sizeof(ep->task_pending));
    memset(&ep->task_result, 0, sizeof(ep->task_result));
    ep->task_queued = ep->task_completed = false;
    /* Keep sequence monotonic across resets so stale ACKs cannot match. */
    ep->task_error = 0;
    ep->epoch++;
    msix_reset(&ep->parent_obj);
}

static void p6_card_reset(DeviceState *dev)
{
    ZCP6Card *card = ZC_SIM_CARD(dev);

    if (card->boot_reset_pending) {
        card->boot_reset_pending = false;
        return;
    }
    if (card->session_socket) {
        p6_session_restart(card);
        return;
    }
    card->epoch++;
    card->task_next_ep = 0;
    for (unsigned i = 0; i < 2; i++) {
        if (card->ep[i]) {
            p6_ep_reset(DEVICE(card->ep[i]));
        }
    }
    /* This memory-only reset preserves DDR; no firmware/model is running. */
}

static void p6_session_restart(ZCP6Card *card)
{
    Error *error = NULL;

    /* Closing tells the supervisor to reap the old model before accepting. */
    p6_session_fail(card, 0);
    card->task_next_ep = 0;
    if (card->epoch == UINT32_MAX) {
        card->session_error = 5;
        return;
    }
    card->epoch++;
    for (unsigned i = 0; i < 2; i++) {
        if (card->ep[i]) {
            p6_ep_reset(DEVICE(card->ep[i]));
        }
    }
    if (!p6_fresh_memory(card, &error) || !p6_export_memory(card, &error)) {
        p6_session_fail(card, 6);
        warn_report_err(error);
    }
}

static void p6_ep_realize(PCIDevice *dev, Error **errp)
{
    ZCP6EP *ep = ZC_PCIE_P6(dev);

    if (!ep->card || !DEVICE(ep->card)->realized || ep->ep_id > 1) {
        error_setg(errp, "P6 requires a realized card link and ep-id=0 or 1");
        return;
    }
    if (ep->card->ep[ep->ep_id]) {
        error_setg(errp, "P6 ep-id must be unique within a card");
        return;
    }
    if (ep->peer_bar_size < (1ULL << 20) ||
        ep->peer_bar_size > (1ULL << 41) ||
        !is_power_of_2(ep->peer_bar_size)) {
        error_setg(errp, "P6 peer-bar-size must be a power of two "
                   "between 1 MiB and 2 TiB");
        return;
    }
    if (ep->window_bar_size < 4096 || ep->window_bar_size > P6_WINDOW_SIZE ||
        !is_power_of_2(ep->window_bar_size)) {
        error_setg(errp, "P6 window-bar-size must be a power of two "
                   "between 4 KiB and 32 MiB");
        return;
    }
    if (pcie_endpoint_cap_init(dev, 0x80) < 0) {
        error_setg(errp, "P6 cannot initialize PCIe capability");
        return;
    }
    pcie_cap_fill_link_ep_usp(dev, QEMU_PCI_EXP_LNK_X8,
        ep->card->pcie_gen == 5 ? QEMU_PCI_EXP_LNK_32GT : QEMU_PCI_EXP_LNK_16GT,
        false);
    pcie_cap_flr_init(dev);
    memory_region_init_io(&ep->bar0, OBJECT(ep), &p6_regs, ep,
                          "zc-p6-control", 0x400000);
    memory_region_init_io(&ep->bar2, OBJECT(ep), &p6_window, ep,
                          "zc-p6-window", ep->window_bar_size);
    pci_register_bar(dev, 0, PCI_BASE_ADDRESS_SPACE_MEMORY |
                     PCI_BASE_ADDRESS_MEM_TYPE_64, &ep->bar0);
    pci_register_bar(dev, 2, PCI_BASE_ADDRESS_SPACE_MEMORY |
                     PCI_BASE_ADDRESS_MEM_TYPE_64, &ep->bar2);
    if (ep->card->pcie_p2p) {
        memory_region_init_io(&ep->bar4, OBJECT(ep), &p6_peer_window, ep,
                              "zc-p6-inbound", ep->peer_bar_size);
        pci_register_bar(dev, 4, PCI_BASE_ADDRESS_SPACE_MEMORY |
                         PCI_BASE_ADDRESS_MEM_TYPE_64 |
                         PCI_BASE_ADDRESS_MEM_PREFETCH, &ep->bar4);
    }
    if (msix_init(dev, 1, &ep->bar0, 0, 0x2000,
                  &ep->bar0, 0, 0x3000, 0, errp)) {
        pcie_cap_exit(dev);
        return;
    }
    msix_vector_use(dev, 0);
    ep->timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, p6_dma_tick, ep);
    ep->hdma_timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, p6_hdma_tick, ep);
    ep->card->ep[ep->ep_id] = ep;
}

static void p6_ep_exit(PCIDevice *dev)
{
    ZCP6EP *ep = ZC_PCIE_P6(dev);

    timer_free(ep->timer);
    timer_free(ep->hdma_timer);
    ep->card->ep[ep->ep_id] = NULL;
    msix_uninit(dev, &ep->bar0, &ep->bar0);
    pcie_cap_exit(dev);
}

static void p6_config_write(PCIDevice *dev, uint32_t addr,
                            uint32_t val, int len)
{
    ZCP6EP *ep = ZC_PCIE_P6(dev);

    if ((addr < PCI_COMMAND + 2 && addr + len > PCI_COMMAND) ||
        (addr < 0x28 && addr + len > 0x20)) {
        ep->route_generation++;
    }
    pci_default_write_config(dev, addr, val, len);
    msix_write_config(dev, addr, val, len);
    pcie_cap_flr_write_config(dev, addr, val, len);
}

static const Property p6_card_props[] = {
    DEFINE_PROP_UINT32("card-id", ZCP6Card, card_id, 0),
    DEFINE_PROP_UINT32("chip-num", ZCP6Card, chip_num, 1),
    DEFINE_PROP_UINT32("die-num", ZCP6Card, die_num, 4),
    DEFINE_PROP_UINT32("pcie-gen", ZCP6Card, pcie_gen, 4),
    DEFINE_PROP_BOOL("test-memory-only", ZCP6Card, test_memory_only, false),
    DEFINE_PROP_BOOL("task-queue", ZCP6Card, task_queue, false),
    DEFINE_PROP_BOOL("pcie-p2p", ZCP6Card, pcie_p2p, false),
    DEFINE_PROP_BOOL("access-trace", ZCP6Card, access_trace, false),
    DEFINE_PROP_BOOL("p2-trace", ZCP6Card, access_trace, false),
    DEFINE_PROP_BOOL("firmware-pcie", ZCP6Card, firmware_pcie, false),
    DEFINE_PROP_UINT32("chip0-ep", ZCP6Card, chip0_ep, 0),
    DEFINE_PROP_UINT32("chip1-ep", ZCP6Card, chip1_ep, 1),
    DEFINE_PROP_UINT32("task-timeout-ms", ZCP6Card, task_timeout_ms, 10000),
    DEFINE_PROP_UINT64("task-max-bytes", ZCP6Card, task_max_bytes, 0),
    DEFINE_PROP_STRING("memory-export-socket", ZCP6Card, memory_export_socket),
    DEFINE_PROP_STRING("session-socket", ZCP6Card, session_socket),
    DEFINE_PROP_UINT32("session-timeout-ms", ZCP6Card,
                       session_timeout_ms, 10000),
};

static const Property p6_ep_props[] = {
    DEFINE_PROP_LINK("card", ZCP6EP, card, TYPE_ZC_SIM_CARD, ZCP6Card *),
    DEFINE_PROP_UINT32("ep-id", ZCP6EP, ep_id, UINT32_MAX),
    DEFINE_PROP_SIZE("peer-bar-size", ZCP6EP, peer_bar_size, P6_PEER_SIZE),
    DEFINE_PROP_SIZE("window-bar-size", ZCP6EP, window_bar_size,
                     P6_WINDOW_SIZE),
};

static const VMStateDescription p6_card_vmstate = {
    .name = TYPE_ZC_SIM_CARD,
    .unmigratable = 1,
};

static const VMStateDescription p6_ep_vmstate = {
    .name = TYPE_ZC_PCIE_P6,
    .unmigratable = 1,
};

static void p6_card_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    dc->realize = p6_card_realize;
    dc->unrealize = p6_card_unrealize;
    dc->vmsd = &p6_card_vmstate;
    dc->desc = "Internal P6 four/eight-die shared card (memory experiment)";
    dc->user_creatable = true;
    dc->hotpluggable = false;
    device_class_set_props(dc, p6_card_props);
    device_class_set_legacy_reset(dc, p6_card_reset);
}

static void p6_ep_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(klass);

    pc->realize = p6_ep_realize;
    pc->exit = p6_ep_exit;
    pc->config_write = p6_config_write;
    pc->vendor_id = 0x16c3;
    pc->device_id = 0xabce; /* Prevent binding the legacy host-demo driver. */
    pc->revision = 6;
    pc->class_id = PCI_CLASS_OTHERS;
    dc->vmsd = &p6_ep_vmstate;
    dc->desc = "Internal P6 dual-entry endpoint (memory experiment)";
    device_class_set_props(dc, p6_ep_props);
    device_class_set_legacy_reset(dc, p6_ep_reset);
}

static const TypeInfo p6_types[] = {
    {
        .name = TYPE_ZC_SIM_CARD,
        .parent = TYPE_DEVICE,
        .instance_size = sizeof(ZCP6Card),
        .instance_init = p6_card_init,
        .instance_finalize = p6_card_finalize,
        .class_init = p6_card_class_init,
    }, {
        .name = TYPE_ZC_PCIE_P6,
        .parent = TYPE_PCI_DEVICE,
        .instance_size = sizeof(ZCP6EP),
        .class_init = p6_ep_class_init,
        .interfaces = (const InterfaceInfo[]) {
            { INTERFACE_PCIE_DEVICE }, { }
        },
    },
};

DEFINE_TYPES(p6_types)
