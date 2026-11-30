/* Internal transport only; guests program the existing DBI/HDMA registers. */
#pragma once
#include "simif.h"
#include "zc-p6-peripheral.h"
#include <chrono>
#include <thread>

static bool p6_register_address(reg_t address) {
  if (address >> 44) return false;
  const reg_t local = address & ((reg_t(1) << 39) - 1);
  return (local >= 0x21300000 && local < 0x21304000) ||
         (local >= 0x21380000 && local < 0x21381000);
}

static bool p6_register_access(processor_t *proc, reg_t address, size_t len,
                               uint8_t *bytes, bool write) {
  if (len != 4 || (address & 3)) return false;
  auto sim = proc->get_simif();
  auto shared = reinterpret_cast<uint8_t *>(sim->addr_to_mem(P6P_ADDRESS));
  auto p = reinterpret_cast<uint8_t *>(sim->addr_to_mem(0x20324000));
  if (!p || !shared || p6p_get(shared, 0) != P6P_MAGIC) return false;
  unsigned chip = proc->get_chip_id(), die = proc->get_die_id();
  if (address & (reg_t(1) << 39)) {
    chip = (address >> 42) & 3;
    die = (address >> 40) & 3;
  } else if (address >> 39) return false;
  if (chip >= sim->get_cfg().chip_num || die != 0) return false;
  if (p6p_get(p, 4)) return false;
  const uint64_t target = (reg_t(chip) << 42) | (reg_t(1) << 39) |
                          (address & ((reg_t(1) << 39) - 1));
  for (unsigned i = 0; i < 8; ++i) p[16 + i] = target >> (8 * i);
  p6p_set(p, 24, len); p6p_set(p, 28, write);
  if (write) memcpy(p + 64, bytes, len);
  p6p_set(p, 4, 1);
  auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(10);
  uint32_t state;
  while ((state = p6p_get(p, 4)) == 1) {
    if (std::chrono::steady_clock::now() >= deadline) {
      fprintf(stderr, "P6 hardware register transport timeout\n");
      _exit(87);
    }
    std::this_thread::sleep_for(std::chrono::microseconds(100));
  }
  if (!write && state == 2) memcpy(bytes, p + 64, len);
  p6p_set(p, 4, 0);
  return state == 2;
}
