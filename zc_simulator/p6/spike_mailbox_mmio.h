/* Internal P6 experiment: CPU local/global access to the destination mailbox. */
#ifndef P6_SPIKE_MAILBOX_MMIO_H
#define P6_SPIKE_MAILBOX_MMIO_H
#include "devices.h"

static bool p6_mailbox_address(reg_t address) {
  const reg_t local = address & ((reg_t(1) << 39) - 1);
  return local >= SM_MAILBOX_BASE && local < SM_MAILBOX_BASE + SM_MAILBOX_SIZE;
}

static bool p6_mailbox_mmio(processor_t *proc, reg_t address, size_t len,
                            uint8_t *bytes, bool store) {
  if (!proc->sm_main || !proc->sm_main->Mailbox || len != 4 || (address & 3))
    return false;
  unsigned chip = proc->get_chip_id(), die = proc->get_die_id();
  if (address & (reg_t(1) << 39)) {
    // SYSID0, GA1: destination chip/die, never the issuer's identity.
    if (address >> 44)
      return false;
    chip = (address >> 42) & 3;
    die = (address >> 40) & 3;
  } else if (address >> 39) {
    // Nonlocal identity bits without GA must not alias the local mailbox.
    return false;
  }
  const reg_t local = address & ((reg_t(1) << 39) - 1);
  return store ? proc->sm_main->Mailbox->store_die(
                     chip, die, local - SM_MAILBOX_BASE, len, bytes)
               : proc->sm_main->Mailbox->load_die(
                     chip, die, local - SM_MAILBOX_BASE, len, bytes);
}
#endif
