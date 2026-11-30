/* Local P6 experiment, included by the isolated snapshot's sm_dispatch.cc. */
bool p6_dispatch_v2_enabled = false;

static uint64_t p6_read_le(const uint8_t *p, size_t n) {
  uint64_t value = 0;
  for (size_t i = 0; i < n; ++i)
    value |= uint64_t(p[i]) << (8 * i);
  return value;
}

static void p6_write_le(uint8_t *p, size_t n, uint64_t value) {
  for (size_t i = 0; i < n; ++i)
    p[i] = value >> (8 * i);
}

bool sm_dispatch_t::p6_load(reg_t addr, size_t len, uint8_t *bytes) {
  uint64_t value = 0;
  size_t width = 4;
  if (addr == P6D_BASE)
    value = P6D_MAGIC;
  else if (addr == P6D_BASE + 4)
    value = P6D_VERSION;
  else if (addr == P6D_CAPACITY)
    value = total_cores;
  else if (addr == P6D_ERROR)
    value = p6_error;
  else if (addr == P6D_BUSY || addr == P6D_DONE) {
    width = 8;
    if (addr == P6D_DONE)
      value = p6_done;
    else
      for (int i = 0; i < total_cores; ++i)
        if (Busys[i])
          value |= uint64_t(1) << i;
  } else if (addr >= P6D_SLOT(0) && addr < P6D_SLOT(total_cores)) {
    unsigned slot = (addr - P6D_SLOT(0)) / 0x80;
    unsigned off = (addr - P6D_SLOT(0)) % 0x80;
    width = 8;
    if (off == 0)
      value = Tasks[slot].PC;
    else if (off == 8)
      value = p6_stacks[slot];
    else if (off >= 16 && off < 80 && !(off % 8))
      value = Tasks[slot].Args[(off - 16) / 8];
    else if (off == 0x50) {
      width = 4;
      value = Exit_codes[slot];
    } else if (off == 0x54) {
      width = 4;
      value = p6_generations[slot];
    } else if (off == 0x58)
      value = Cores[slot]->get_id();
    else
      return false;
  } else
    return false;
  if (len != width || addr % width)
    return false;
  p6_write_le(bytes, len, value);
  return true;
}

bool sm_dispatch_t::p6_store(processor_t *caller, reg_t addr, size_t len,
                             const uint8_t *bytes) {
  // Rejected writes latch an error without throwing a guest MMIO fault.
  auto reject = [this](uint32_t error) {
    if (!p6_error)
      p6_error = error;
    return true;
  };
  if (!p6_dispatch_v2_enabled || addr < P6D_BASE || addr >= P6D_END)
    return false;
  if ((len != 4 && len != 8) || addr % len)
    return reject(P6D_ERR_ACCESS);
  const uint64_t value = p6_read_le(bytes, len);
  if (addr == P6D_COMPLETE) {
    if (len != 4)
      return reject(P6D_ERR_ACCESS);
    // No software-supplied slot number: the MMU supplies the actual processor.
    for (int i = 0; i < total_cores; ++i)
      if (Cores[i] == caller) {
        if (!Busys[i])
          return reject(P6D_ERR_TASK);
        throw sm_npucore_exit_t(uint32_t(value));
      }
    return reject(P6D_ERR_CALLER);
  }
  if (!caller || caller->get_id() != 0)
    return reject(P6D_ERR_CALLER);
  if (addr == P6D_ERROR) {
    if (len != 4 || value)
      return reject(P6D_ERR_ACCESS);
    p6_error = 0;
    return true;
  }
  const uint64_t valid = (uint64_t(1) << total_cores) - 1;
  if (addr == P6D_SUBMIT || addr == P6D_ACK) {
    if (len != 8)
      return reject(P6D_ERR_ACCESS);
    if (!value || (value & ~valid))
      return reject(P6D_ERR_MASK);
    if (addr == P6D_ACK) {
      if ((value & p6_done) != value)
        return reject(P6D_ERR_TASK);
      p6_done &= ~value;
      return true;
    }
    // Validate the entire mask before changing any core or descriptor.
    for (int i = 0; i < total_cores; ++i)
      if ((value >> i) & 1) {
        if (Busys[i])
          return reject(P6D_ERR_BUSY);
        if ((p6_done >> i) & 1)
          return reject(P6D_ERR_UNACKED);
        if (!Tasks[i].PC || (Tasks[i].PC & 1) || !p6_stacks[i] ||
            (p6_stacks[i] & 15))
          return reject(P6D_ERR_TASK);
        if (p6_generations[i] == UINT32_MAX)
          return reject(P6D_ERR_OVERFLOW);
      }
    npu_started = true;
    for (int i = 0; i < total_cores; ++i)
      if ((value >> i) & 1) {
        Busys[i] = true;
        Exit_codes[i] = 0;
        ++p6_generations[i];
        dispatch(i);
      }
    return true;
  }
  if (addr >= P6D_SLOT(0) && addr < P6D_SLOT(total_cores)) {
    unsigned slot = (addr - P6D_SLOT(0)) / 0x80;
    unsigned off = (addr - P6D_SLOT(0)) % 0x80;
    if (len != 8 || off >= 80 || off % 8)
      return reject(P6D_ERR_ACCESS);
    if (Busys[slot])
      return reject(P6D_ERR_BUSY);
    if ((p6_done >> slot) & 1)
      return reject(P6D_ERR_UNACKED);
    if (off == 0)
      Tasks[slot].PC = value;
    else if (off == 8)
      p6_stacks[slot] = value;
    else
      Tasks[slot].Args[(off - 16) / 8] = value;
    return true;
  }
  return reject(P6D_ERR_ACCESS);
}
