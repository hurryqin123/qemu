#!/usr/bin/env python3
"""Exercise P5 HDMA/ATU register programming against P6 dual-EP hardware."""
import argparse
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import struct
import time
from run_memory import QTest, REPO, HERE
from config import load


def atu(p, ep, index, base, limit, target, inbound=False, bar=None):
    r=p.regs[ep]+0x300000+index*0x200+(0x100 if inbound else 0)
    for off,value in [(4,0),(0,0x2000),(8,base&0xffffffff),(12,base>>32),
                      (16,limit&0xffffffff),(20,target&0xffffffff),(24,target>>32),
                      (28,0),(32,limit>>32),
                      (4,0x80000000 | ((1<<30)|(bar<<8) if bar is not None else 0))]:
        p.wr(r+off,value)


def start(p,ep,ch,source,dest,size,*,direct=True,desc=None):
    b=p.regs[ep]+0x380000+ch*0x100
    for off,value in [(0x8c,5),(0,1),(0x34,2|(0x200 if direct else 0)|(1 if desc else 0)),
                      (0x38,0),(0x88,0x50),(0x18,2 if desc else 0),(0x1c,size)]:
        p.wr(b+off,value)
    for off,value in [(0x20,source),(0x28,dest),(0x10,desc or 0)]:
        p.wr(b+off,value&0xffffffff);p.wr(b+off+4,value>>32)
    p.wr(b+4,1)
    return b


def case(work,args,dies):
    cfg=replace(load(HERE/f'profiles/{dies}die-dual-ep.json'),pcie_gen=args.pcie_gen)
    p=QTest(work,args.qemu,cfg,access_trace=getattr(args,"access_trace",False))
    checks={}
    def check(name,ok):
        checks[name]=bool(ok)
        if not ok:raise AssertionError(name)
    try:
        local=cfg.regions()[-1]['base']+0x800000
        for ep in range(2):
            # Same byte offsets/fields used by the P5 driver, all 16 channels.
            for ch in range(16):
                data=bytes((i+ep*31+ch*7)&255 for i in range(544))
                host=0x12000003+ep*0x10000+ch*0x800
                dest=local+ep*0x100000+ch*0x1000
                if ch&1:p.write(host,data)
                else:
                    p.window(ep,dest)
                    for i in range(0,len(data),4):p.wr(p.windows[ep]+i,int.from_bytes(data[i:i+4],'little'))
                b=start(p,ep,ch,host if ch&1 else dest,dest if ch&1 else host,len(data))
                p.step(3)
                check(f'ep{ep}_ch{ch}_status',p.rd(b+0x80)==3 and p.rd(b+0x84)==1 and p.rd(b+0x1c)==0)
                check(f'ep{ep}_ch{ch}_write_only',p.rd(b+4)==0 and p.rd(b+0x8c)==0)
                if ch&1:
                    p.window(ep,dest)
                    actual=b''.join(p.rd(p.windows[ep]+i).to_bytes(4,'little') for i in range(0,len(data),4))
                else:actual=p.read(host,len(data))
                check(f'ep{ep}_ch{ch}_data',actual==data)
                p.wr(b+0x8c,1);check(f'ep{ep}_ch{ch}_W1C',p.rd(b+0x84)==0)
            # Outbound non-direct DMA must actually traverse the ATU.
            host=0x14000000+ep*0x10000;alias=0x18010000000
            atu(p,ep,0,alias,alias+8191,host)
            data=bytes(range(256))*2;p.write(host,data)
            b=start(p,ep,1,alias,local,512,direct=False);p.step(3)
            p.window(ep,local)
            check(f'ep{ep}_outbound_translate',p.rd(b+0x84)==1 and p.rd(p.windows[ep]+4)==int.from_bytes(data[4:8],'little'))
            # Inbound BAR2 match offsets are independent of the programmed Base.
            atu(p,ep,0,0,0,local,inbound=True,bar=2)
            p.wr(p.windows[ep]+0x100,0xaabbcc00+ep)
            atu(p,ep,0,0,0,local,inbound=True,bar=4)
            p.window(ep,local+0x100)
            check(f'ep{ep}_BAR2_match',p.rd(p.windows[ep])==0xaabbcc00+ep)
            # Address match: inclusive Limit and earliest matching invalid entry.
            atu(p,ep,0,p.windows[ep]+0x200,p.windows[ep]+0x203,local,inbound=True)
            p.wr(p.windows[ep]+0x200,0x13579bdf)
            p.wr(p.windows[ep]+0x204,0x2468ace0)
            p.window(ep,local)
            atu(p,ep,0,0,0,local,inbound=True,bar=4)
            check(f'ep{ep}_inbound_limit',p.rd(p.windows[ep])==0x13579bdf)
            # Linked descriptor -> link -> last element, same P5 24-byte format.
            host=0x16000000+ep*0x10000;p.write(host,bytes(range(64)))
            desc=local+0x20000
            records=struct.pack('<IIQQ',1,32,host,local+0x30000)
            records+=struct.pack('<IIQQ',5,0,desc+48,0)
            records+=struct.pack('<IIQQ',3,32,host+32,local+0x30020)
            p.window(ep,desc)
            for i in range(0,len(records),4):p.wr(p.windows[ep]+i,int.from_bytes(records[i:i+4],'little'))
            b=start(p,ep,1,0,0,0,desc=desc);p.step(6)
            p.window(ep,local+0x30000)
            check(f'ep{ep}_linked',p.rd(b+0x84)==1 and p.rd(p.windows[ep]+60)==0x3f3e3d3c)
            # P5 local DDR1 operands and descriptor pointers remain usable.
            owner = ep if dies == 8 else 0
            plain = 0x4000900000
            resolved = (owner << 42) | (1 << 39) | plain
            data = bytes((i * 17 + ep) & 255 for i in range(544))
            p.write(host, data)
            b = start(p, ep, 1, host, plain, len(data))
            p.step(3)
            p.window(ep, resolved)
            actual = b''.join(p.rd(p.windows[ep] + i).to_bytes(4, 'little')
                              for i in range(0, len(data), 4))
            check(f'ep{ep}_local_DDR1_read', p.rd(b + 0x84) == 1 and actual == data)
            b = start(p, ep, 0, plain, host + 0x1000, len(data))
            p.step(3)
            check(f'ep{ep}_local_DDR1_write', p.rd(b + 0x84) == 1 and
                  p.read(host + 0x1000, len(data)) == data)
            descriptor = struct.pack('<IIQQ', 3, len(data), host, plain + 0x2000)
            p.window(ep, resolved + 0x1000)
            for i in range(0, len(descriptor), 4):
                p.wr(p.windows[ep] + i, int.from_bytes(descriptor[i:i+4], 'little'))
            b = start(p, ep, 1, 0, 0, 0, desc=plain + 0x1000)
            p.step(3)
            p.window(ep, resolved + 0x2000)
            check(f'ep{ep}_local_descriptor', p.rd(b + 0x84) == 1 and
                  p.rd(p.windows[ep] + 540) == int.from_bytes(data[540:544], 'little'))
            # A matched invalid entry cannot fall through to a later valid one.
            atu(p, ep, 1, alias, alias + 8191, host)
            p.wr(p.regs[ep] + 0x300000, 0x2001)
            b = start(p, ep, 1, alias, local, 64, direct=False)
            p.step(3)
            check(f'ep{ep}_outbound_invalid_first', p.rd(b + 0x84) == 4)
            p.wr(p.regs[ep] + 0x300000, 0x2000)
            p.wr(p.regs[ep] + 0x300204, 0)
            # AddressMatch owns errors, including requests crossing Limit.
            atu(p, ep, 0, p.windows[ep], p.windows[ep] + 1, local, inbound=True)
            atu(p, ep, 1, 0, 0, local + 0x4000, inbound=True, bar=2)
            p.window(ep, local + 0x5000)
            check(f'ep{ep}_inbound_invalid_first', p.rd(p.windows[ep]) == 0xffffffff)
            p.wr(p.regs[ep] + 0x300104, 0)
            p.wr(p.regs[ep] + 0x300304, 0)
            # Reprogramming ATU cancels an in-flight hardware channel.
            b = start(p, ep, 1, host, local, 16384)
            p.step(1)
            p.wr(p.regs[ep] + 0x30001c, 7)
            p.step(6)
            check(f'ep{ep}_ATU_mutation_cancels', p.rd(b + 0x84) == 4 and
                  p.rd(b + 0x1c) > 0)
            # The P5 reserved word is read/write and does not disable an entry.
            b = start(p, ep, 1, alias, local, 64, direct=False)
            p.step(3)
            check(f'ep{ep}_ATU_reserved_word', p.rd(b + 0x84) == 1)
            # Test data size is not a hardware task limit (exceeds 1 MiB).
            large = data * 1930
            for offset in range(0, len(large), 4096):
                p.write(host + offset, large[offset:offset+4096])
            b = start(p, ep, 1, host, local, len(large))
            p.step(300)
            check(f'ep{ep}_over_1MiB', p.rd(b + 0x84) == 1 and p.rd(b + 0x1c) == 0)
            b = start(p, ep, 0, local, host + 0x200000, len(large))
            p.step(300)
            actual = b''.join(p.read(host + 0x200000 + offset,
                                    min(4096, len(large) - offset))
                              for offset in range(0, len(large), 4096))
            check(f'ep{ep}_over_1MiB_data', p.rd(b + 0x84) == 1 and
                  actual == large)
            # No BME, missing translation, zero length and stop must fail cleanly.
            p.cfgwrite(ep,4,2)
            b=start(p,ep,1,host,local,64);p.step(2)
            check(f'ep{ep}_BME_rejected',p.rd(b+0x84)==4)
            p.cfgwrite(ep,4,6)
            b=start(p,ep,1,alias+8192,local,64,direct=False);p.step(2)
            check(f'ep{ep}_ATU_miss',p.rd(b+0x84)==4)
            b=start(p,ep,1,host,local,0);check(f'ep{ep}_zero',p.rd(b+0x84)==4)
            b=start(p,ep,1,host,local,8192);p.wr(b,0);p.step(3)
            check(f'ep{ep}_stop',p.rd(b+0x84)==4 and p.rd(b+0x80)==3)
        # Both functions in flight, FLR must cancel only that function.
        for ep in range(2):
            for off in (0,0x200,0x100):p.wr(p.regs[ep]+0x300004+off,0)
            start(p,ep,1,0x12000000,local+ep*0x10000,16384)
        p.step(1);p.flr(0);p.step(7)
        for off,val in ((0x10,p.regs[0]),(0x14,0),(0x18,p.windows[0]),(0x1c,0),(4,6)):p.cfgwrite(0,off,val)
        check('FLR_sibling_survives',p.rd(p.regs[1]+0x380184)==1 and p.rd(p.regs[0]+0x380184)==0)
        return dict(passed=True,checks=checks)
    finally:
        p.close()
        (work/'checks.json').write_text(json.dumps(checks,indent=2)+'\n')


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu',type=Path,default=REPO/'build/qemu-system-x86_64')
    ap.add_argument('--pcie-gen',type=int,choices=(4,5),default=5)
    ap.add_argument('--access-trace',action='store_true')
    args=ap.parse_args();work=HERE/'evidence'/f'hardware-{time.time_ns()}';work.mkdir()
    result=dict(passed=False,qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(),cases={})
    try:
        for dies in (4,8):
            folder=work/f'{dies}die';folder.mkdir();result['cases'][str(dies)]=case(folder,args,dies)
            print(dies,'die',len(result['cases'][str(dies)]['checks']),'checks PASS',flush=True)
        result['passed']=True
    finally:
        (work/'results.json').write_text(json.dumps(result,indent=2)+'\n');print('Evidence:',work,flush=True)
if __name__=='__main__':main()
