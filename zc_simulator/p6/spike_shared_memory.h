/* Internal local P6 experiment; installed only in an isolated Spike snapshot. */
#pragma once
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <map>
#include <set>
#include <stdexcept>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

struct p6_memory_spec {
  uint64_t size;
  int fd;
};
static std::map<uint64_t, p6_memory_spec> p6_shared_regions;

static void p6_add_shared_region(const char *text) {
  unsigned long long base, size;
  int fd, end = 0;
  if (sscanf(text, "%llx:%llx:%d%n", &base, &size, &fd, &end) != 3 ||
      text[end] || fd < 0 || !size || (base & 4095) || (size & 4095) ||
      !p6_shared_regions.emplace(base, p6_memory_spec{size, fd}).second)
    throw std::runtime_error("invalid/duplicate --p6-shared-ddr=hexbase:hexsize:fd");
}

static void p6_validate_shared_regions(const cfg_t &cfg) {
  if (p6_shared_regions.empty())
    return;
  if (!cfg.runtime_func || !cfg.sm_glb_en || cfg.chip_id_bw != 2 ||
      cfg.die_id_bw != 2 || cfg.hartid_bw != 5 || cfg.die_num != 4 ||
      (cfg.chip_num != 1 && cfg.chip_num != 2))
    throw std::runtime_error("P6 shared DDR requires explicit P6 runtime topology");
  std::map<uint64_t, uint64_t> expected{{SM_DDR0_BASE, SM_DDR0_SIZE}};
  for (unsigned chip = 0; chip < cfg.chip_num; ++chip)
    for (unsigned die = 0; die < cfg.die_num; ++die)
      expected.emplace(cfg.trans_addr(chip, die, SM_DDR1_BASE), SM_DDR1_SIZE);
  if (expected.size() != p6_shared_regions.size())
    throw std::runtime_error("P6 shared DDR requires every declared DDR region");
  std::set<std::pair<dev_t, ino_t>> identities;
  for (const auto &item : p6_shared_regions) {
    const auto found = expected.find(item.first);
    struct stat st;
    const int seals = fcntl(item.second.fd, F_GET_SEALS);
    const int required = F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL;
    if (found == expected.end() || found->second != item.second.size ||
        fstat(item.second.fd, &st) || !S_ISREG(st.st_mode) ||
        uint64_t(st.st_size) != item.second.size || seals < 0 ||
        (seals & required) != required || (seals & F_SEAL_WRITE) ||
        (fcntl(item.second.fd, F_GETFL) & O_ACCMODE) != O_RDWR ||
        !identities.emplace(st.st_dev, st.st_ino).second)
      throw std::runtime_error("P6 shared DDR descriptor/topology validation failed");
  }
}

class p6_shared_mem_t final : public abstract_mem_t {
  char *data;
  reg_t length;
public:
  explicit p6_shared_mem_t(const p6_memory_spec &spec) : length(spec.size) {
    void *mapping = mmap(nullptr, length, PROT_READ | PROT_WRITE,
                         MAP_SHARED, spec.fd, 0);
    if (mapping == MAP_FAILED)
      throw std::runtime_error("P6 mmap shared DDR failed");
    data = static_cast<char *>(mapping);
    close(spec.fd);
  }
  ~p6_shared_mem_t() override { munmap(data, length); }
  bool load(reg_t addr, size_t count, uint8_t *bytes) override {
    if (addr > length || count > length - addr)
      return false;
    memcpy(bytes, data + addr, count);
    return true;
  }
  bool store(reg_t addr, size_t count, const uint8_t *bytes) override {
    if (addr > length || count > length - addr)
      return false;
    memcpy(data + addr, bytes, count);
    return true;
  }
  char *contents(reg_t addr) override { return addr < length ? data + addr : nullptr; }
  reg_t size() override { return length; }
  void dump(std::ostream &) override {
    throw std::runtime_error("P6 sparse shared DDR dump is unsupported");
  }
};

static abstract_mem_t *p6_make_memory(const mem_cfg_t &region) {
  const auto found = p6_shared_regions.find(region.get_base());
  if (found == p6_shared_regions.end())
    return new mem_t(region.get_size());
  return new p6_shared_mem_t(found->second);
}
