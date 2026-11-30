#!/usr/bin/env python3
"""Real cross-card CP and bidirectional hardware mailbox/ECLIC notifications."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import time
from multicard_platform import Platform
from run_memory import HERE, REPO
from run_hardware import start as hdma_start

from model_paths import BUILD
DDR=0x4000000000
MB=0x18019000
RECORD=0x900000
DATA=0xa00000
CONTROL=0x20040000

def global_addr(die,local):return (die<<40)|(1<<39)|local

def remote(own_die,peer,target_die,local):
    return (1<<44)|((own_die//4)<<42)|(1<<39)|0x10000000|(peer<<24)|(target_die<<17)|local

def case(work,args,cards,dies):
    elf=work/'probe.elf'
    command=[str(args.cc),'-O2','-g','-Wall','-Wextra','-Werror','-march=rv64imac_zicsr',
             '-mabi=lp64','-mcmodel=medany','-msmall-data-limit=0','-ffreestanding',
             '-fno-builtin','-fno-stack-protector','-nostdlib','-nostartfiles',
             '-Wl,--no-relax','-Wl,--build-id=none','-Wl,-T,'+str(HERE/'runtime/link.ld'),
             f'-DDIE_COUNT={dies}','-o',str(elf),str(HERE/'runtime/mailbox.S'),
             str(HERE/'runtime/crosscard_mailbox.c'),str(HERE/'runtime/dma_cp.S')]
    (work/'compile-command.json').write_text(json.dumps(command,indent=2))
    subprocess.run(command,check=True,capture_output=True)
    checks={};jobs=[];p=None
    def check(name,ok):
        checks[name]=bool(ok)
        if not ok:raise AssertionError(name)
    try:
        p=Platform(work,args,dies,cards,firmware=elf,ready_address=CONTROL,ready_value=0x50364d42)
        end=time.monotonic()+45
        while not all(struct.unpack('<I',p.local_read(c*2,CONTROL,4))[0]==0x50364d42 for c in range(cards)):
            if time.monotonic()>end:raise RuntimeError('worker startup timeout')
            time.sleep(.02)
        for c in range(cards):
            for ep in range(2):
                index=c*2+ep
                for die in range(dies):
                    base=p.peers[index]+0x100000+die*0x20000
                    p.atu(index,die*2,base,base+0xffff,global_addr(die,DDR+DATA),inbound=True)
                    p.atu(index,die*2+1,base+0x10000,base+0x10fff,global_addr(die,MB),inbound=True)
                for peer in range(cards):
                    if peer==c:continue
                    low=0x10000000|(peer<<24)
                    base=(3<<39)|low
                    p.atu(index,peer,base,base+dies*0x20000-1,p.peers[peer*2+ep]+0x100000)
        def rec(card,die,bank):
            return struct.unpack('<17Q',p.local_read(card*2,global_addr(die,DDR+RECORD+bank*0x200),17*8))
        seq=0
        for source in range(cards):
            for peer in range(cards):
                if peer==source:continue
                source_dies=range(dies) if cards==2 else (0,dies-1)
                for sd in source_dies:
                    td=dies-1-sd
                    banks=range(6) if cards==2 else (0,2)
                    for bank in banks:
                        for round_id in range(2):
                            seq+=1;sep=source*2+sd//4;tep=peer*2+sd//4
                            ack=remote(td,source,sd,0x10000+2*0x68+2*12+8)
                            notify=remote(sd,peer,td,0x10000+bank*0x68+12+8)
                            destination=remote(sd,peer,td,0)
                            src=global_addr(sd,DDR+DATA+0x1000)
                            p.local_write(source*2,src,struct.pack('<136I',*(seq^i for i in range(136))))
                            p.local_write(peer*2,global_addr(td,DDR+DATA),bytes([0xad])*544)
                            rx=rec(peer,td,bank);tx=rec(source,sd,2)
                            p.local_write(peer*2,global_addr(td,DDR+RECORD+bank*0x200+80),struct.pack('<2Q',seq,ack))
                            # Pending while INTEN=0 must survive until enabled.
                            masked=(seq==1)
                            if masked:p.wr(p.peers[tep]+0x100000+td*0x20000+0x10000+bank*0x68+4,0)
                            p.local_write(source*2,global_addr(sd,DDR+RECORD+2*0x200+80),
                                          struct.pack('<7Q',seq,0,src,destination,notify,136,0))
                            p.local_write(source*2,global_addr(sd,DDR+RECORD+2*0x200+8),struct.pack('<Q',seq))
                            if masked:
                                end=time.monotonic()+10
                                status_addr=p.peers[tep]+0x100000+td*0x20000+0x10000+bank*0x68
                                while not p.rd(status_addr)&2:
                                    if time.monotonic()>end:raise RuntimeError('masked pending timeout')
                                    p.step();time.sleep(.005)
                                check('remote_pending_while_masked',rec(peer,td,bank)[5]==rx[5] and rec(source,sd,2)[2]!=seq)
                                p.wr(status_addr+4,6)
                            end=time.monotonic()+10
                            while True:
                                current=rec(source,sd,2);received=rec(peer,td,bank)
                                if current[3] or received[3]:raise RuntimeError(('firmware error',current,received))
                                if current[2]==seq:break
                                if time.monotonic()>end:raise RuntimeError(('round timeout',seq,current,received))
                                p.step();time.sleep(.005)
                            name=f'{source}:{sd}->{peer}:{td}:bank{bank}:round{round_id}'
                            check(name+'_IRQ_ACK',received[4]==seq and received[5]==rx[5]+1 and
                                  current[6]==seq and current[7]==tx[7]+1 and
                                  received[8]==td*32+((1,2,16,17,18,19)[bank]) and
                                  received[9]&0x3ff==(137 if bank<2 else 19)+6)
                            check(name+'_data',p.local_read(peer*2,global_addr(td,DDR+DATA),544)==struct.pack('<136I',*(seq^i for i in range(136))))
                            jobs.append(dict(source_card=source,source_die=sd,target_card=peer,target_die=td,bank=bank,
                                             sequence=seq,source_syspa=hex(src),destination_syspa=hex(destination),
                                             notify_syspa=hex(notify),ack_syspa=hex(ack)))
        # Hardware HDMA across switch uses both directions and both requesters.
        for ep in range(2):
            target=global_addr(dies-1,DDR+DATA)
            value=bytes([0x51+ep])*544
            source=global_addr(0,DDR+DATA+0x1000)
            p.local_write(0,source,value)
            bus=p.peers[2+ep]+0x100000+(dies-1)*0x20000
            b=hdma_start(p,ep,0,source,bus,544);p.step(3)
            check(f'ep{ep}_HDMA_peer_push',p.rd(b+0x84)==1 and p.local_read(2,target,544)==value)
            b=hdma_start(p,ep,1,bus,source+0x1000,544);p.step(3)
            check(f'ep{ep}_HDMA_peer_pull',p.rd(b+0x84)==1 and p.local_read(0,source+0x1000,544)==value)
            # A SYSID1 operand reaches the same exit and outbound ATU as CP.
            exit_die = ep * 4 if dies == 8 else 0
            outbound_source = remote(exit_die, 1, dies - 1, 0)
            b = hdma_start(p, ep, 0, source, outbound_source, 544, direct=False)
            p.step(3)
            if dies == 4 and ep == 1:
                check('HDMA_SYSID1_wrong_exit_rejected', p.rd(b + 0x84) == 4)
            else:
                check(f'ep{ep}_HDMA_SYSID1', p.rd(b + 0x84) == 1 and
                      p.local_read(2, target, 544) == value)
        # Retire the prior host-driven HDMA IRQ status before firmware owns it.
        for ep in range(2):
            for ch in range(16):p.wr(p.regs[ep]+0x38008c+ch*0x100,5)
        # Firmware configures original DBI ATU/HDMA and takes actual MCU IRQ60.
        for chip in range(dies//4):
            sd=chip*4;seq+=1
            source=global_addr(sd,DDR+DATA+0x2000);host=0x18000000+chip*0x10000
            expected=bytes([0x72+chip])*544
            p.local_write(0,source,expected)
            for ch in (0,1):
                seq+=1
                record_addr=global_addr(sd,DDR+RECORD)
                before=struct.unpack('<17Q',p.local_read(0,record_addr,136))
                src,dst=(source,host) if ch==0 else (host,source+0x1000)
                p.local_write(0,record_addr+80,struct.pack('<7Q',seq,0,src,dst,0,136,0x48440000|ch))
                p.local_write(0,record_addr+8,struct.pack('<Q',seq))
                end=time.monotonic()+15
                while True:
                    r=struct.unpack('<17Q',p.local_read(0,record_addr,136))
                    if r[3]:raise RuntimeError(('HDMA firmware error',r))
                    if r[2]==seq:break
                    if time.monotonic()>end:raise RuntimeError(('HDMA IRQ timeout',r))
                    p.step();time.sleep(.005)
                check(f'chip{chip}_HDMA{ch}_MCU_IRQ60',r[7]==before[7]+1 and r[9]&0x3ff==60)
                actual=p.read(host,544) if ch==0 else p.local_read(0,source+0x1000,544)
                check(f'chip{chip}_HDMA{ch}_data',actual==expected)
        check('all_sessions_alive',all(p.rd(r+0x24)==2 for r in p.regs))
        return dict(passed=True,checks=checks,jobs=jobs,cards=cards,dies=dies)
    finally:
        if p:p.close()
        (work/'checks.json').write_text(json.dumps(dict(checks=checks,jobs=jobs),indent=2)+'\n')

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--cards',type=int,choices=(2,8),default=2)
    ap.add_argument('--dies',type=int,choices=(4,8),default=8)
    ap.add_argument('--pcie-gen',type=int,choices=(4,5),default=5)
    ap.add_argument('--qemu',type=Path,default=REPO/'build/qemu-system-x86_64')
    ap.add_argument('--spike',type=Path,default=BUILD/'objects/spike')
    ap.add_argument('--system-config',type=Path,default=BUILD/'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc',type=Path,default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--access-trace', action='store_true')
    args=ap.parse_args();work=HERE/'evidence'/f'crosscard-mailbox-{args.cards}-{args.dies}-{time.time_ns()}';work.mkdir()
    result=dict(passed=False)
    try:
        result=case(work,args,args.cards,args.dies)
        result['sha256']={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in
                          (args.qemu,args.spike,HERE/'runtime/crosscard_mailbox.c',Path(__file__))}
        print(len(result['checks']),'checks',len(result['jobs']),'CP/IRQ/ACK rounds PASS')
    finally:
        (work/'results.json').write_text(json.dumps(result,indent=2)+'\n');print('Evidence:',work,flush=True)
if __name__=='__main__':main()
