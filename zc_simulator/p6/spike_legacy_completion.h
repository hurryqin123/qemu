/* Internal P6 compatibility for the old runtime BIN completion stores. */
#pragma once

static bool p6_legacy_completion(processor_t *caller, reg_t address,
                                 size_t length, const uint8_t *bytes) {
  if (length != 4 || (address & 3) || !caller || !caller->sm_main)
    return false;
  const unsigned cores[] = {1, 2, 16, 17, 18, 19};
  unsigned local = 6;
  for (unsigned i = 0; i < 6; ++i)
    if (caller->get_core_id() == cores[i]) local = i;
  if (local == 6) return false;
  const unsigned flat = (caller->get_chip_id() * caller->get_cfg().die_num +
                         caller->get_die_id()) * 6 + local;
  const unsigned sparse = (caller->get_chip_id() * caller->get_cfg().die_num +
                           caller->get_die_id()) * 32 + local;
  const reg_t offset = address - SM_DISPATCH_BASE;
  // Old BINs encode local, flat, or sparse slots. These encodings cannot
  // select another processor's state; completion uses the actual caller.
  if (offset != 0x10 + 4 * local && offset != 0x10 + 4 * flat &&
      offset != 0x10 + 4 * sparse)
    return false;
  return caller->sm_main->Dispatch->p6_store(caller, P6D_COMPLETE, length, bytes);
}
