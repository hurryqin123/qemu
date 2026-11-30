/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Internal P6 functional switch route. All QEMU work runs under the BQL. */
#define P6_PEER_SIZE (1ULL << 35)
#define P6_PROXY_OFFSET 0x300000
#define P6_PROXY_MAGIC 0x50365058
#define P6_PROXY_DATA 64
#define P6_PROXY_SIZE 4096

/* Valid flags distinguish an address of zero from an unresolved stage. */
typedef struct P6RouteTrace {
    const char *stage;
    bool noc_valid, pci_valid, target_valid;
    uint64_t noc, pci, target;
    ZCP6EP *peer;
} P6RouteTrace;

static void p6_access_trace(ZCP6Card *card, ZCP6EP *ep,
                            const char *engine, const char *domain,
                            uint64_t address, uint64_t local, uint32_t len,
                            bool write, int channel, const P6RouteTrace *r,
                            const uint8_t *bytes, bool ok)
{
    if (!card->access_trace) {
        return;
    }
    bool sample = bytes && len >= 4 && (write || ok);
    p6_trace(card, ep, "p6_access",
             "\"engine\":\"%s\",\"address_domain\":\"%s\","
             "\"address\":\"0x%" PRIx64 "\",\"local_operand\":\"0x%" PRIx64 "\","
             "\"length\":%u,\"write\":%s,\"channel\":%d,"
             "\"noc_addr\":\"0x%" PRIx64 "\",\"noc_addr_valid\":%s,"
             "\"pci_addr\":\"0x%" PRIx64 "\",\"pci_addr_valid\":%s,"
             "\"target_syspa\":\"0x%" PRIx64 "\",\"target_syspa_valid\":%s,"
             "\"peer_card\":%d,\"peer_ep\":%d,\"peer_epoch\":%u,"
             "\"data32\":\"0x%08x\",\"data32_valid\":%s,"
             "\"stage\":\"%s\",\"result\":\"%s\","
             "\"phase\":\"transaction_returned\",\"hart_id\":null,\"task_id\":null",
             engine, domain, address, local, len, write ? "true" : "false", channel,
             r->noc, r->noc_valid ? "true" : "false",
             r->pci, r->pci_valid ? "true" : "false",
             r->target, r->target_valid ? "true" : "false",
             r->peer ? (int)r->peer->card->card_id : -1,
             r->peer ? (int)r->peer->ep_id : -1,
             r->peer ? r->peer->card->epoch : 0,
             sample ? ldl_le_p(bytes) : 0, sample ? "true" : "false",
             r->stage, ok ? "ok" : "rejected");
}

static uint32_t *p6_atu_reg(ZCP6EP *ep, hwaddr addr)
{
    unsigned region = (addr - 0x300000) / 0x200;
    unsigned off = (addr - 0x300000) % 0x200;
    bool inbound = off >= 0x100;

    off &= 0xff;
    if (region >= 32 || off > 0x20 || (off & 3)) {
        return NULL;
    }
    return inbound ? &ep->inbound[region][off / 4] :
                     &ep->outbound[region][off / 4];
}

/* First enabled matching region owns both successful and invalid requests. */
static bool p6_translate(uint32_t entries[32][9], uint64_t addr,
                         uint64_t len, uint64_t *output)
{
    if (!len || addr > UINT64_MAX - (len - 1)) {
        return false;
    }
    for (unsigned i = 0; i < 32; i++) {
        uint32_t *r = entries[i];
        uint64_t base = ((uint64_t)r[3] << 32) | r[2];
        uint64_t limit = ((uint64_t)((r[0] & 0x2000) ? r[8] : r[3]) << 32) |
                         r[4];
        uint64_t target = ((uint64_t)r[6] << 32) | r[5];

        if (!(r[1] & 0x80000000u) || addr < base || addr > limit) {
            continue;
        }
        if ((r[0] & ~0x2000u) || (r[1] & ~0x80000000u) ||
            len - 1 > limit - addr || target > UINT64_MAX - (addr - base) ||
            target + (addr - base) > UINT64_MAX - (len - 1)) {
            return false;
        }
        *output = target + (addr - base);
        return true;
    }
    return false;
}

static PCIBus *p6_common_bus(PCIDevice *a, PCIDevice *b)
{
    for (PCIBus *x = pci_get_bus(a); !pci_bus_is_root(x);
         x = pci_get_bus(x->parent_dev)) {
        for (PCIBus *y = pci_get_bus(b); !pci_bus_is_root(y);
             y = pci_get_bus(y->parent_dev)) {
            if (x == y) {
                return x;
            }
        }
    }
    return NULL;
}

static bool p6_bridge_windows(PCIDevice *dev, PCIBus *common,
                               uint64_t addr, uint64_t len)
{
    for (PCIBus *bus = pci_get_bus(dev); bus != common;
         bus = pci_get_bus(bus->parent_dev)) {
        PCIDevice *br = bus->parent_dev;
        uint64_t base = pci_bridge_get_base(br, PCI_BASE_ADDRESS_MEM_PREFETCH);
        uint64_t limit = pci_bridge_get_limit(br,
                                               PCI_BASE_ADDRESS_MEM_PREFETCH);

        if (!(pci_get_word(br->config + PCI_COMMAND) & PCI_COMMAND_MEMORY) ||
            addr < base || addr > limit || len - 1 > limit - addr) {
            return false;
        }
    }
    return true;
}

static bool p6_upstream_enabled(PCIDevice *dev, PCIBus *common)
{
    for (PCIBus *bus = pci_get_bus(dev); bus != common;
         bus = pci_get_bus(bus->parent_dev)) {
        if (!(pci_get_word(bus->parent_dev->config + PCI_COMMAND) &
              PCI_COMMAND_MASTER)) {
            return false;
        }
    }
    return true;
}

static uint64_t p6_hash(uint64_t hash, uint64_t value)
{
    return (hash ^ value) * 1099511628211ULL;
}

/* Conservative functional policy: any fabric reconfiguration aborts old CP. */
static uint64_t p6_route_signature(void)
{
    uint64_t h = 1469598103934665603ULL;

    for (GSList *it = p6_cards; it; it = it->next) {
        ZCP6Card *card = it->data;

        if (!card->pcie_p2p) {
            continue;
        }
        h = p6_hash(h, card->card_id);
        h = p6_hash(h, card->epoch);
        h = p6_hash(h, card->session_state);
        for (unsigned n = 0; n < 2; n++) {
            ZCP6EP *ep = card->ep[n];
            PCIDevice *dev;

            if (!ep) {
                continue;
            }
            dev = &ep->parent_obj;
            h = p6_hash(h, ep->epoch);
            h = p6_hash(h, ep->route_generation);
            h = p6_hash(h, pci_get_word(dev->config + PCI_COMMAND));
            h = p6_hash(h, pci_get_bar_addr(dev, 4));
            for (unsigned i = 0; i < 32; i++) {
                for (unsigned j = 0; j < 9; j++) {
                    h = p6_hash(h, ep->outbound[i][j]);
                    h = p6_hash(h, ep->inbound[i][j]);
                }
            }
            for (PCIBus *bus = pci_get_bus(dev); !pci_bus_is_root(bus);
                 bus = pci_get_bus(bus->parent_dev)) {
                PCIDevice *br = bus->parent_dev;

                h = p6_hash(h, pci_get_word(br->config + PCI_COMMAND));
                for (unsigned off = 0x18; off <= 0x2c; off += 4) {
                    h = p6_hash(h, pci_get_long(br->config + off));
                }
            }
        }
    }
    return h;
}

/* Decode SYS_PA first; the old NOC aperture overlaps sysid0 die1 DDR. */
static ZCP6EP *p6_egress(ZCP6Card *card, uint64_t syspa, uint64_t len)
{
    unsigned chip = (syspa >> 42) & 3;
    uint64_t low = syspa & (P6_GLOBAL - 1);

    if (!card->pcie_p2p || (syspa >> 44) != 1 ||
        !(syspa & P6_GLOBAL) || ((syspa >> 40) & 3) != 0 ||
        chip >= card->chip_num || !len || len > P6_GLOBAL - low) {
        return NULL;
    }
    return card->ep[chip ? card->chip1_ep : card->chip0_ep];
}

/* Same DWC unrolled inbound fields as the P5 hardware profile. */
static int p6_inbound_translate(ZCP6EP *ep, unsigned bar_index, uint64_t off,
                                 uint64_t len, uint64_t *syspa)
{
    uint64_t bar = pci_get_bar_addr(&ep->parent_obj, bar_index);

    if (!len || bar == PCI_BAR_UNMAPPED || off > UINT64_MAX - bar) {
        return -1;
    }
    for (unsigned i = 0; i < 32; i++) {
        uint32_t *r = ep->inbound[i];
        uint64_t base = ((uint64_t)r[3] << 32) | r[2];
        uint64_t limit = ((uint64_t)((r[0] & 0x2000) ? r[8] : r[3]) << 32) | r[4];
        uint64_t target = ((uint64_t)r[6] << 32) | r[5], delta;
        uint64_t address = bar + off;

        if (!(r[1] & 0x80000000u) ||
            ((r[1] & (1u << 19)) && ((r[0] >> 20) & 7))) {
            continue;
        }
        if (r[1] & (1u << 30)) {
            if (((r[1] >> 8) & 7) != bar_index) {
                continue;
            }
            uint64_t size = bar_index == 4 ? ep->peer_bar_size : ep->window_bar_size;
            if (off >= size || len > size - off) {
                return -1;
            }
            delta = off;
        } else {
            if (address < base || address > limit) {
                continue;
            }
            if (len - 1 > limit - address) {
                return -1;
            }
            delta = address - base;
        }
        if ((r[0] & ~0x702000u) || (r[1] & ~0xc0080700u) ||
            target > UINT64_MAX - delta ||
            target + delta > UINT64_MAX - (len - 1)) {
            return -1;
        }
        *syspa = target + delta;
        return 1;
    }
    return 0;
}

static bool p6_peripheral_address(uint64_t address)
{
    uint64_t local = address & (P6_GLOBAL - 1);
    return address & P6_GLOBAL && !(address >> 44) &&
           local >= 0x18019000 && local < 0x1801a000;
}

/* Shared registers are consumed by the model on its own simulation thread. */
static bool p6_card_access(ZCP6Card *card, uint64_t address, uint64_t len,
                            uint8_t *bytes, bool write)
{
    if (p6_peripheral_address(address)) {
        unsigned chip = (address >> 42) & 3, die = (address >> 40) & 3;
        if (chip >= card->chip_num || die >= card->die_num) {
            return false;
        }
        return p6p_mailbox(card->ddr0.data + P6P_OFFSET, chip * 4 + die,
                           address & (P6_GLOBAL - 1), len, bytes, write);
    }
    uint8_t *p = p6_local(card, address, len);
    if (!p) {
        return false;
    }
    if (write) {
        memcpy(p, bytes, len);
    } else {
        memcpy(bytes, p, len);
    }
    return true;
}

/* No fallback to Host RAM or raw peer DDR if translation/topology fails. */
static ZCP6EP *p6_route_target(ZCP6Card *card, uint64_t syspa, uint64_t len,
                          ZCP6EP **source, uint64_t *noc, uint64_t *pciaddr,
                          uint64_t *target_syspa, P6RouteTrace *trace)
{
    ZCP6EP *ep = p6_egress(card, syspa, len), *target = NULL;
    PCIDevice *dev;
    PCIBus *common;

    *source = ep;
    trace->stage = "egress";
    if (!ep || !p6_data_available(card)) {
        return NULL;
    }
    dev = &ep->parent_obj;
    *noc = (3ULL << 39) | (syspa & (P6_GLOBAL - 1));
    trace->noc = *noc;
    trace->noc_valid = true;
    trace->stage = "source_bme";
    if (!(pci_get_word(dev->config + PCI_COMMAND) & PCI_COMMAND_MASTER)) {
        return NULL;
    }
    trace->stage = "outbound_atu";
    if (!p6_translate(ep->outbound, *noc, len, pciaddr)) {
        return NULL;
    }
    trace->pci = *pciaddr;
    trace->pci_valid = true;
    trace->stage = "switch_target";
    for (GSList *it = p6_cards; it; it = it->next) {
        ZCP6Card *peer = it->data;

        if (!peer->pcie_p2p) {
            continue;
        }
        for (unsigned n = 0; n < 2; n++) {
            ZCP6EP *candidate = peer->ep[n];
            uint64_t bar;

            if (!candidate) {
                continue;
            }
            bar = pci_get_bar_addr(&candidate->parent_obj, 4);
            if (bar == PCI_BAR_UNMAPPED || *pciaddr < bar ||
                *pciaddr - bar >= candidate->peer_bar_size) {
                continue;
            }
            if (target || peer == card ||
                len > candidate->peer_bar_size - (*pciaddr - bar)) {
                return NULL;
            }
            target = candidate;
        }
    }
    trace->peer = target;
    trace->stage = "destination_ready_memory";
    if (!target || !p6_data_available(target->card) ||
        !(pci_get_word(target->parent_obj.config + PCI_COMMAND) &
          PCI_COMMAND_MEMORY)) {
        return NULL;
    }
    trace->stage = "switch_bridge";
    common = p6_common_bus(dev, &target->parent_obj);
    if (!common || !p6_upstream_enabled(dev, common) ||
        !p6_bridge_windows(&target->parent_obj, common,
                                      *pciaddr, len)) {
        return NULL;
    }
    uint64_t bar = pci_get_bar_addr(&target->parent_obj, 4);
    trace->stage = "inbound_atu";
    if (p6_inbound_translate(target, 4, *pciaddr - bar, len, target_syspa) != 1) {
        return NULL;
    }
    trace->target = *target_syspa;
    trace->target_valid = true;
    trace->stage = "target_syspa";
    if (!(*target_syspa & P6_GLOBAL) || *target_syspa >> 44) {
        return NULL;
    }
    trace->stage = "target_access";
    return target;
}

static uint8_t *p6_route(ZCP6Card *card, uint64_t syspa, uint64_t len,
                          ZCP6EP **source, uint64_t *noc, uint64_t *pciaddr,
                          uint64_t *target_syspa)
{
    P6RouteTrace trace = { 0 };
    ZCP6EP *target = p6_route_target(card, syspa, len, source, noc,
                                    pciaddr, target_syspa, &trace);
    if (!target || (!card->firmware_pcie &&
                    !p6_task_buffer(target->card, *target_syspa, len))) {
        return NULL;
    }
    return p6_local(target->card, *target_syspa, len);
}

static bool p6_task_operand(ZCP6Card *card, P6Task *task, uint64_t addr,
                             uint64_t len)
{
    ZCP6EP *ep;
    uint64_t noc, pciaddr, target;
    unsigned chip;

    if (p6_task_buffer(card, addr, len)) {
        return true;
    }
    chip = (addr >> 42) & 3;
    if (task->opcode != P6T_DMA_CP || !card->pcie_p2p ||
        ldl_le_p(card->ddr0.data + P6_PROXY_OFFSET + 12) != P6_PROXY_MAGIC ||
        chip >= card->chip_num ||
        (task->mask & ~(UINT64_C(0xffffff) << (chip * 24)))) {
        return false;
    }
    return p6_route(card, addr, len, &ep, &noc, &pciaddr, &target) != NULL;
}

static bool p6_proxy_operand(P6Task *task, uint64_t addr, uint32_t len,
                              bool write)
{
    uint64_t base = write ? task->dest : task->source;
    uint64_t size = (uint64_t)task->words * 4;

    return task->opcode == P6T_DMA_CP && addr >= base &&
           addr - base < size && len <= size - (addr - base);
}

static uint32_t p6_route_reg(ZCP6EP *ep, hwaddr addr)
{
    uint64_t value;

    switch (addr & ~7) {
    case 0x500:
        value = ep->card->pcie_p2p;
        break;
    case 0x508:
        value = ep->p2p_requests;
        break;
    case 0x510:
        value = ep->p2p_bytes;
        break;
    case 0x518:
        value = ep->p2p_errors;
        break;
    case 0x520:
        value = ep->last_syspa;
        break;
    case 0x528:
        value = ep->last_noc;
        break;
    case 0x530:
        value = ep->last_pcie;
        break;
    case 0x538:
        value = ep->last_target;
        break;
    case 0x540:
        value = ep->card->chip0_ep;
        break;
    case 0x548:
        value = ep->card->chip1_ep;
        break;
    default: return 0;
    }
    return addr & 4 ? value >> 32 : value;
}

static void p6_proxy_tick(void *opaque)
{
    ZCP6Card *card = opaque;
    uint8_t *p = card->ddr0.data + P6_PROXY_OFFSET;
    uint32_t state = le32_to_cpu(qatomic_load_acquire((uint32_t *)(p + 4)));

    if (state == 1) {
        uint64_t addr = ldq_le_p(p + 16), noc = 0, pciaddr = 0, target = 0;
        uint32_t len = ldl_le_p(p + 24), write = ldl_le_p(p + 28);
        ZCP6EP *ep = p6_egress(card, addr, len);
        ZCP6EP *destination = NULL;
        P6RouteTrace trace = { .stage = "proxy_validation" };
        bool accepted;

        if (ldl_le_p(p) == P6_PROXY_MAGIC &&
            ldl_le_p(p + 8) == card->epoch && len && len <= P6_PROXY_SIZE &&
            write <= 1 &&
            (card->firmware_pcie ||
             (card->task_active &&
              p6_proxy_operand(&card->active_task, addr, len, write) &&
              ((addr >> 42) & 3) < card->chip_num &&
              !(card->active_task.mask &
                ~(UINT64_C(0xffffff) << (((addr >> 42) & 3) * 24))) &&
              card->active_task.route_signature == p6_route_signature()))) {
            destination = p6_route_target(card, addr, len, &ep, &noc, &pciaddr, &target, &trace);
        }
        if (ep) {
            ep->p2p_requests++;
            ep->last_syspa = addr;
            ep->last_noc = noc;
            ep->last_pcie = pciaddr;
            ep->last_target = target;
        }
        accepted = destination &&
            (card->firmware_pcie || p6_task_buffer(destination->card, target, len)) &&
            p6_card_access(destination->card, target, len, p + P6_PROXY_DATA, write);
        p6_access_trace(card, ep, "npu_proxy", "sys_pa", addr, 0, len,
                        write != 0, -1, &trace,
                        len <= P6_PROXY_SIZE && write <= 1 ? p + P6_PROXY_DATA : NULL,
                        accepted);
        if (accepted) {
            ep->p2p_bytes += len;
            qatomic_store_release((uint32_t *)(p + 4), cpu_to_le32(2));
        } else {
            if (ep) {
                ep->p2p_errors++;
            }
            qatomic_store_release((uint32_t *)(p + 4), cpu_to_le32(3));
            /* DMA callers may ignore mmio failure. Fail the session. */
            p6_session_fail(card, 9);
        }
    }
    timer_mod(card->proxy_timer,
              qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1);
}

static uint64_t p6_peer_read(void *opaque, hwaddr offset, unsigned size)
{
    ZCP6EP *ep = opaque;
    uint64_t syspa = 0;
    uint8_t bytes[4];
    uint32_t value = UINT32_MAX;
    int match = p6_inbound_translate(ep, 4, offset, size, &syspa);
    bool accepted = p6_data_available(ep->card) && match == 1 &&
                    p6_card_access(ep->card, syspa, size, bytes, false);
    if (accepted) {
        value = ldl_le_p(bytes);
    } else {
        ep->error = 1;
    }
    p6_bar_trace(ep, 4, offset, size, value, false, syspa,
                  match == 1, accepted, "inbound_atu");
    return value;
}

static void p6_peer_write(void *opaque, hwaddr offset, uint64_t value,
                           unsigned size)
{
    ZCP6EP *ep = opaque;
    uint64_t syspa = 0;
    uint8_t bytes[4];
    int match = p6_inbound_translate(ep, 4, offset, size, &syspa);
    stl_le_p(bytes, value);
    bool accepted = p6_data_available(ep->card) && match == 1 &&
                    p6_card_access(ep->card, syspa, size, bytes, true);
    if (!accepted) {
        ep->error = 1;
    }
    p6_bar_trace(ep, 4, offset, size, value, true, syspa,
                  match == 1, accepted, "inbound_atu");
}
