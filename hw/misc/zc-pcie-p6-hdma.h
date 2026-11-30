/* SPDX-License-Identifier: GPL-2.0-or-later */
/* P5 HDMA v0 register semantics, with P6 memory and requester routing. */
#define P6_HDMA_BASE 0x380000
#define P6_HW_PROXY 0x324000

/* A local DDR1 operand belongs to the controller's unique exit die. */
static uint8_t *p6_hdma_local(ZCP6EP *ep, uint64_t addr, uint64_t len)
{
    ZCP6Card *card = ep->card;
    if (addr >= P6_DDR1_BASE && addr - P6_DDR1_BASE < P6_DDR1_SIZE) {
        unsigned owner = 0, owners = 0;
        for (unsigned chip = 0; chip < card->chip_num; chip++) {
            if ((chip ? card->chip1_ep : card->chip0_ep) == ep->ep_id ||
                card->chip_num == 1) {
                owner = chip;
                owners++;
            }
        }
        if (owners != 1) {
            return NULL;
        }
        addr |= P6_GLOBAL | ((uint64_t)owner << 42);
    }
    return p6_local(card, addr, len);
}

static void p6_hdma_irq(ZCP6EP *ep)
{
    bool level = false;
    for (unsigned i = 0; i < 16; i++) {
        uint32_t st = ep->hdma[i].r[0x84 / 4];
        uint32_t cfg = ep->hdma[i].r[0x88 / 4];
        level |= ((st & 1) && (cfg & (1u << 4)) && !(cfg & 1)) ||
                 ((st & 4) && (cfg & (1u << 6)) && !(cfg & 4));
    }
    uint8_t *p = ep->card->ddr0.data + P6P_OFFSET;
    unsigned off = P6P_IRQ_LEVEL + ep->ep_id * 4;
    if (p6p_get(p, off) != level) {
        p6p_set(p, off, level);
        p6p_changed(p, P6P_IRQ_SEQUENCE);
        if (level) {
            msix_notify(&ep->parent_obj, 0);
        }
    }
}

static void p6_hdma_finish(ZCP6EP *ep, P6HDMA *c, bool error)
{
    p6_trace(ep->card, ep, "p6_hdma_completion",
             "\"channel\":%u,\"result\":\"%s\",\"remaining\":%u,"
             "\"was_busy\":%s",
             (unsigned)(c - ep->hdma), error ? "error" : "ok", c->remaining,
             c->busy ? "true" : "false");
    c->busy = false;
    c->r[0x80 / 4] = 3;
    c->r[0x84 / 4] |= error ? 4 : 1;
    p6_hdma_irq(ep);
}

static void p6_hdma_cancel(ZCP6EP *ep)
{
    for (unsigned i = 0; i < 16; i++) {
        if (ep->hdma[i].busy) {
            p6_hdma_finish(ep, &ep->hdma[i], true);
        }
    }
}

static uint64_t p6_hdma_signature(ZCP6EP *ep)
{
    uint64_t hash = p6_route_signature();
    hash = p6_hash(hash, ep->card->epoch);
    hash = p6_hash(hash, ep->epoch);
    hash = p6_hash(hash, ep->route_generation);
    hash = p6_hash(hash, pci_get_word(ep->parent_obj.config + PCI_COMMAND));
    return hash;
}

static uint32_t p6_hdma_read(ZCP6EP *ep, hwaddr addr)
{
    unsigned idx = (addr - P6_HDMA_BASE) / 0x100;
    unsigned off = (addr - P6_HDMA_BASE) % 0x100;
    if (idx < 16 && off < 0xac) {
        return off == 4 || off == 0x8c ? 0 : ep->hdma[idx].r[off / 4];
    }
    ep->error = 3;
    return UINT32_MAX;
}

static void p6_hdma_write(ZCP6EP *ep, hwaddr addr, uint32_t value)
{
    unsigned idx = (addr - P6_HDMA_BASE) / 0x100;
    unsigned off = (addr - P6_HDMA_BASE) % 0x100;
    if (idx >= 16) {
        ep->error = 3;
        return;
    }
    P6HDMA *c = &ep->hdma[idx];
    if (off == 0x8c) {
        c->r[0x84 / 4] &= ~value;
    } else if (off == 0 && !(value & 1)) {
        if (c->busy) {
            p6_hdma_finish(ep, c, true);
        }
        c->r[0] = value & 1;
    } else if (off == 4) {
        if (c->busy || value != 1 || !c->r[0] || !p6_data_available(ep->card) ||
            c->r[0x38 / 4] || (c->r[0x34 / 4] & ~0x203u) ||
            !(c->r[0x34 / 4] & 2)) {
            p6_hdma_finish(ep, c, true);
            return;
        }
        c->linked = c->r[0x34 / 4] & 1;
        c->desc = ((uint64_t)c->r[5] << 32) | c->r[4];
        c->src = ((uint64_t)c->r[9] << 32) | c->r[8];
        c->dst = ((uint64_t)c->r[11] << 32) | c->r[10];
        c->signature = p6_hdma_signature(ep);
        c->remaining = c->linked ? 0 : c->r[7];
        c->elements = c->desc_control = 0;
        c->busy = true;
        c->r[0x80 / 4] = 1;
        if (!c->linked && !c->remaining) {
            p6_hdma_finish(ep, c, true);
        }
        timer_mod(ep->hdma_timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 1);
    } else if (off < 0x80 && !c->busy) {
        c->r[off / 4] = value;
    } else if (off == 0x88) {
        c->r[off / 4] = value;
    } else {
        ep->error = 3;
    }
    p6_hdma_irq(ep);
}

/* Host IOVAs use this EP's DMA AddressSpace. Peer BARs use the switch route. */
static bool p6_hdma_bus(ZCP6EP *ep, uint64_t address, uint8_t *bytes,
                         unsigned len, bool write, P6RouteTrace *trace)
{
    PCIDevice *dev = &ep->parent_obj;
    ZCP6EP *target = NULL;
    uint64_t off = 0, syspa;
    trace->stage = "source_bme";
    if (!(pci_get_word(dev->config + PCI_COMMAND) & PCI_COMMAND_MASTER)) {
        return false;
    }
    trace->stage = "switch_target";
    for (GSList *it = p6_cards; it; it = it->next) {
        ZCP6Card *card = it->data;
        for (unsigned i = 0; i < 2; i++) {
            ZCP6EP *candidate = card->ep[i];
            if (!candidate || !card->pcie_p2p) {
                continue;
            }
            uint64_t bar = pci_get_bar_addr(&candidate->parent_obj, 4);
            if (bar == PCI_BAR_UNMAPPED || address < bar ||
                address - bar >= candidate->peer_bar_size) {
                continue;
            }
            if (target || card == ep->card || len > candidate->peer_bar_size - (address - bar)) {
                return false;
            }
            target = candidate;
            off = address - bar;
        }
    }
    trace->peer = target;
    if (target) {
        trace->stage = "switch_bridge";
        PCIBus *common = p6_common_bus(dev, &target->parent_obj);
        if (!common || !p6_data_available(target->card) ||
            !(pci_get_word(target->parent_obj.config + PCI_COMMAND) & PCI_COMMAND_MEMORY) ||
            !p6_upstream_enabled(dev, common) ||
            !p6_bridge_windows(&target->parent_obj, common, address, len)) {
            return false;
        }
        trace->stage = "inbound_atu";
        if (p6_inbound_translate(target, 4, off, len, &syspa) != 1) {
            return false;
        }
        trace->target = syspa;
        trace->target_valid = true;
        trace->stage = "target_access";
        return p6_card_access(target->card, syspa, len, bytes, write);
    }
    trace->stage = "host_dma_as";
    MemTxAttrs attrs = { .memory = true };
    return pci_dma_rw(dev, address, bytes, len,
                       write ? DMA_DIRECTION_FROM_DEVICE : DMA_DIRECTION_TO_DEVICE,
                       attrs) == MEMTX_OK;
}

static void p6_hdma_tick(void *opaque)
{
    ZCP6EP *ep = opaque;
    bool again = false;
    for (unsigned idx = 0; idx < 16; idx++) {
        P6HDMA *c = &ep->hdma[idx];
        bool read = idx & 1;
        if (!c->busy) {
            continue;
        }
        if (!p6_data_available(ep->card) || c->signature != p6_hdma_signature(ep)) {
            p6_hdma_finish(ep, c, true);
            continue;
        }
        if (c->linked && !c->remaining) {
            uint8_t *d = p6_hdma_local(ep, c->desc, 24);
            if (!d || (c->desc & 7) || ++c->elements > 4096) {
                p6_hdma_finish(ep, c, true);
                continue;
            }
            uint32_t ctl = ldl_le_p(d);
            if ((ctl & ~7u) || (ctl & 1) != ((c->r[6] >> 1) & 1)) {
                p6_hdma_finish(ep, c, true);
                continue;
            }
            if (ctl & 4) {
                c->desc = ldq_le_p(d + 8);
                if (ctl & 2) {
                    c->r[6] ^= 2;
                }
                again = true;
                continue;
            }
            c->desc_control = ctl;
            c->remaining = ldl_le_p(d + 4);
            c->src = ldq_le_p(d + 8);
            c->dst = ldq_le_p(d + 16);
            if (!c->remaining) {
                p6_hdma_finish(ep, c, true);
                continue;
            }
        }
        uint64_t original = read ? c->src : c->dst;
        uint64_t local_addr = read ? c->dst : c->src;
        uint64_t remote = original, iova;
        P6RouteTrace trace = { .stage = "egress" };
        const char *domain = c->r[0x34 / 4] & 0x200 ? "dma_bus_address" :
                             original >> 44 ? "sys_pa" : "noc_address";
        if (c->r[0x34 / 4] & 0x200) {
            iova = remote;
        } else {
            if (remote >> 44) {
                if (p6_egress(ep->card, remote, c->remaining) != ep) {
                    p6_access_trace(ep->card, ep, "hdma", domain, original,
                                    local_addr, c->remaining, !read, idx,
                                    &trace, NULL, false);
                    p6_hdma_finish(ep, c, true);
                    continue;
                }
                remote = (3ULL << 39) | (remote & (P6_GLOBAL - 1));
            }
            trace.noc = remote;
            trace.noc_valid = true;
            trace.stage = "outbound_atu";
            if (!p6_translate(ep->outbound, remote, c->remaining, &iova)) {
                p6_access_trace(ep->card, ep, "hdma", domain, original,
                                local_addr, c->remaining, !read, idx,
                                &trace, NULL, false);
                p6_hdma_finish(ep, c, true);
                continue;
            }
        }
        trace.pci = iova;
        trace.pci_valid = true;
        trace.stage = "local_operand";
        uint8_t *local = p6_hdma_local(ep, local_addr, c->remaining);
        if (!local || c->src > UINT64_MAX - (c->remaining - 1) ||
            c->dst > UINT64_MAX - (c->remaining - 1)) {
            p6_access_trace(ep->card, ep, "hdma", domain, original,
                            local_addr, c->remaining, !read, idx,
                            &trace, NULL, false);
            p6_hdma_finish(ep, c, true);
            continue;
        }
        unsigned n = MIN(c->remaining, 4096 - (iova & 4095));
        uint8_t bytes[4096];
        if (!read) {
            memcpy(bytes, local, n);
        }
        bool accepted = p6_hdma_bus(ep, iova, bytes, n, !read, &trace);
        p6_access_trace(ep->card, ep, "hdma", domain, original,
                        local_addr, n, !read, idx, &trace, bytes, accepted);
        if (!accepted) {
            p6_hdma_finish(ep, c, true);
            continue;
        }
        if (read) {
            memcpy(local, bytes, n);
        }
        c->src += n;
        c->dst += n;
        c->remaining -= n;
        c->r[7] = c->remaining;
        if (!c->remaining) {
            if (!c->linked || (c->desc_control & 2)) {
                p6_hdma_finish(ep, c, false);
            } else if (c->desc > UINT64_MAX - 24) {
                p6_hdma_finish(ep, c, true);
            } else {
                c->desc += 24;
            }
        }
        again |= c->busy;
    }
    if (again) {
        timer_mod(ep->hdma_timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 1);
    }
}

/* Separate model->QEMU DBI transport avoids blocking QEMU's device thread. */
static void p6_hardware_tick(void *opaque)
{
    ZCP6Card *card = opaque;
    uint8_t *p = card->ddr0.data + P6_HW_PROXY;
    if (p6p_get(p, 4) == 1) {
        uint64_t addr = ldq_le_p(p + 16), local = addr & (P6_GLOBAL - 1);
        unsigned chip = (addr >> 42) & 3;
        uint32_t len = p6p_get(p, 24), write = p6p_get(p, 28);
        bool valid = len == 4 && !(local & 3) && write <= 1 &&
                     !(addr >> 44) && (addr & P6_GLOBAL) &&
                     !((addr >> 40) & 3) && chip < card->chip_num;
        unsigned id = chip ? card->chip1_ep : card->chip0_ep;
        ZCP6EP *ep = card->ep[id];
        uint32_t value = ldl_le_p(p + 64);
        if (valid && ep && local >= 0x21300000 && local < 0x21304000) {
            uint32_t *r = p6_atu_reg(ep, local - 0x21000000);
            valid = r != NULL;
            if (r) {
                if (write) {
                    p6_hdma_cancel(ep);
                    ep->route_generation++;
                    *r = value;
                } else {
                    value = *r;
                }
            }
        } else if (valid && ep && local >= 0x21380000 && local < 0x21381000) {
            if (write) {
                p6_hdma_write(ep, local - 0x21000000, value);
            } else {
                value = p6_hdma_read(ep, local - 0x21000000);
            }
        } else {
            valid = false;
        }
        p6_trace(card, ep, "p6_dbi",
                 "\"actor\":\"device_proxy\",\"address_domain\":\"sys_pa\","
                 "\"address\":\"0x%" PRIx64 "\",\"length\":%u,\"write\":%s,"
                 "\"value\":\"0x%08x\",\"result\":\"%s\"",
                 addr, len, write ? "true" : "false", value,
                 valid ? "returned" : "rejected");
        stl_le_p(p + 64, value);
        p6p_set(p, 4, valid ? 2 : 3);
    }
    timer_mod(card->hardware_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1);
}
