/* Internal local P6 adapter; no changes to the original simulator checkout. */
#pragma once
#include <chrono>
#include <mutex>
#include <thread>

static bool p6_pcie_proxy_enabled = false;

class p6_pcie_proxy_t final : public abstract_device_t {
  uint8_t *mailbox;
  std::mutex lock;

  static uint32_t read32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 |
           uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
  }
  static void put32(uint8_t *p, uint32_t v) {
    for (unsigned i = 0; i < 4; ++i) p[i] = v >> (8 * i);
  }
  [[noreturn]] static void fail() {
    fprintf(stderr, "P6 PCIe proxy failed; terminating model to prevent false CP completion\n");
    fflush(stderr);
    _exit(86);
  }
  bool access(reg_t addr, size_t len, uint8_t *bytes, bool write) {
    std::lock_guard<std::mutex> guard(lock);
    while (len) {
      const size_t chunk = std::min(len, size_t(4096));
      if (__atomic_load_n(reinterpret_cast<uint32_t *>(mailbox + 4),
                          __ATOMIC_ACQUIRE) != 0) fail();
      const uint64_t syspa = addr + (1ULL << 44);
      for (unsigned i = 0; i < 8; ++i) mailbox[16 + i] = syspa >> (8 * i);
      put32(mailbox + 24, chunk);
      put32(mailbox + 28, write);
      if (write) memcpy(mailbox + 64, bytes, chunk);
      __atomic_store_n(reinterpret_cast<uint32_t *>(mailbox + 4), 1,
                       __ATOMIC_RELEASE);
      auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(10);
      uint32_t state;
      while ((state = __atomic_load_n(reinterpret_cast<uint32_t *>(mailbox + 4),
                                      __ATOMIC_ACQUIRE)) == 1) {
        if (std::chrono::steady_clock::now() >= deadline) fail();
        std::this_thread::sleep_for(std::chrono::microseconds(100));
      }
      if (state != 2) fail();
      if (!write) memcpy(bytes, mailbox + 64, chunk);
      __atomic_store_n(reinterpret_cast<uint32_t *>(mailbox + 4), 0,
                       __ATOMIC_RELEASE);
      addr += chunk;
      bytes += chunk;
      len -= chunk;
    }
    return true;
  }
public:
  explicit p6_pcie_proxy_t(uint8_t *p) : mailbox(p) {
    if (read32(p) != 0x50365058 || !read32(p + 8) || read32(p + 4))
      throw std::runtime_error("P6 PCIe proxy requires pcie-p2p=on fresh card memory");
  }
  bool load(reg_t addr, size_t len, uint8_t *bytes) override {
    return access(addr, len, bytes, false);
  }
  bool store(reg_t addr, size_t len, const uint8_t *bytes) override {
    return access(addr, len, const_cast<uint8_t *>(bytes), true);
  }
  reg_t size() override { return 1ULL << 44; }
};

static void p6_install_pcie_proxy(sim_t &sim,
    const std::vector<std::pair<reg_t, abstract_mem_t *>> &mems) {
  if (!p6_pcie_proxy_enabled) return;
  if (!p6_dispatch_v2_enabled || p6_shared_regions.empty())
    throw std::runtime_error("P6 PCIe proxy requires shared DDR and dispatcher v2");
  for (const auto &mem : mems) {
    if (mem.first == 0x20000000) {
      auto p = reinterpret_cast<uint8_t *>(mem.second->contents(0x300000));
      sim.add_device(1ULL << 44, std::make_shared<p6_pcie_proxy_t>(p));
      __atomic_store_n(reinterpret_cast<uint32_t *>(p + 12), 0x50365058,
                       __ATOMIC_RELEASE);
      fprintf(stderr, "P6 PCIe SYS_PA proxy enabled (exit die0)\n");
      return;
    }
  }
  throw std::runtime_error("P6 PCIe proxy missing DDR0");
}
