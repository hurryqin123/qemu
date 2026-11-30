/* Real CP -> remote mailbox IRQ -> destination data check -> remote ACK. */
#include <stdint.h>
#include "../p6_dispatch_abi.h"
#define DDR 0x4000000000ULL
#define MB 0x18019000ULL
#define CONTROL 0x20040000ULL
#define RECORD 0x900000ULL
#define DATA 0xa00000ULL
struct record {
    uint64_t ready, command, done, error, received, received_count;
    uint64_t acked, ack_count, hart, cause, expected, ack_address;
    uint64_t source, destination, notify, words, tag;
};
extern void worker_entry(void), irq_entry(void), npu_dma_cp(const uint64_t *);
static volatile uint32_t *word(uint64_t a) {return (volatile uint32_t *)a;}
static volatile uint64_t *wide(uint64_t a) {return (volatile uint64_t *)a;}
static void fence(void) {__asm__ volatile("fence rw,rw" ::: "memory");}
static uint64_t hart(void) {uint64_t h;__asm__ volatile("csrr %0,mhartid":"=r"(h));return h;}
static unsigned bank_for(unsigned h) {h&=31;return h<16?h-1:h-14;}
static volatile struct record *record(void) {
    return (volatile struct record *)(DDR+RECORD+bank_for(hart())*0x200);
}
static uint64_t global(unsigned die,uint64_t local) {return ((uint64_t)die<<40)|(1ULL<<39)|local;}
static void pair(uint64_t a,uint64_t v) {*word(a)=(uint32_t)v;*word(a+4)=v>>32;}
static uint64_t readpair(uint64_t a) {return *word(a)|((uint64_t)*word(a+4)<<32);}
static void send(uint64_t address,uint32_t seq,uint32_t tag) {
    *word(address)=seq;*word(address+4)=tag;fence();*word(address+8)=1;
}
void irq_main(void) {
    unsigned bank=bank_for(hart()),base_irq=bank<2?137:19;
    volatile struct record *r=record();uint64_t cause;
    __asm__ volatile("csrr %0,mcause":"=r"(cause));
    unsigned irq=cause&0x3ff;
    if (bank==0 && irq==60 && (r->tag>>16)==0x4844) {
        unsigned channel=r->tag&1;
        uint64_t reg=global((hart()>>5)&~3U,0x21380000)+channel*0x100;
        uint32_t status=*word(reg+0x84);
        if(status!=1) r->error=7;
        *word(reg+0x8c)=5;
        volatile uint8_t *c=(void *)(0x20000+0x1000+60*4);
        c[1]=0;c[0]=0;
        r->cause=cause;r->acked=r->command;++r->ack_count;
        return;
    }
    if (!(cause>>63)||irq<base_irq||irq>base_irq+7) {
        uint64_t value;__asm__ volatile("csrr %0,mtval":"=r"(value));
        r->cause=cause;r->words=value;r->error=0x100|irq;return;
    }
    unsigned channel=base_irq+7-irq;
    uint64_t base=MB+bank*0x68;
    uint32_t seq=*word(base+8+channel*12),tag=*word(base+12+channel*12);
    *word(base)=1U<<channel;fence();
    r->hart=hart();r->cause=cause;
    if(seq!=r->expected||tag!=(seq^0x4d420000U)) {r->error=2;return;}
    if(channel==1) {
        for(unsigned i=0;i<136;i++) if(*word(DDR+DATA+i*4)!=(seq^i)) {r->error=3;return;}
        r->received=seq;++r->received_count;fence();
        send(r->ack_address,seq,tag);
    } else if(channel==2) {r->acked=seq;++r->ack_count;}
    else r->error=4;
}
void worker_main(uint64_t slot) {
    unsigned bank=slot%6;
    volatile struct record *r=record();
    uint64_t vector=(uint64_t)irq_entry;
    __asm__ volatile("csrw mtvec,%0"::"r"(vector));
    uint64_t eclic=bank<2?0x20000ULL:0x9020000ULL;
    for(unsigned channel=1;channel<=2;channel++) {
        unsigned irq=(bank<2?137:19)+7-channel;
        volatile uint8_t *c=(void *)(eclic+0x1000+irq*4);
        c[1]=1;c[2]=0;c[3]=0x80;
        if(c[1]!=1||c[2]!=0||c[3]!=0x80) r->error=5;
    }
    if(bank==0) {
        volatile uint8_t *c=(void *)(eclic+0x1000+60*4);
        c[1]=0;c[2]=0;c[3]=0x80;
    }
    *word(MB+bank*0x68+4)=6;
    __asm__ volatile("csrs mie,%0;csrs mstatus,%1"::"r"(0x800UL),"r"(8UL));
    r->hart=hart();fence();r->ready=1;
    uint64_t previous=0;
    for(;;) {
        uint64_t seq=r->command;
        if(!seq||seq==previous) continue;
        fence();
        if(bank==0 && (r->tag>>16)==0x4844) {
            unsigned ch=r->tag&1;
            uint64_t base=global((hart()>>5)&~3U,0x21380000)+ch*0x100;
            uint64_t atu=global((hart()>>5)&~3U,0x21300000)+31*0x200;
            uint64_t alias=0x18010000000ULL, host=(ch?r->source:r->destination);
            *word(atu+4)=0;*word(atu)=0x2000;
            pair(atu+8,alias);*word(atu+16)=(uint32_t)(alias+4095);
            pair(atu+20,host);*word(atu+28)=0;*word(atu+32)=(alias+4095)>>32;
            *word(atu+4)=0x80000000U;
            if(readpair(atu+20)!=host) r->error=8;
            *word(base+0x8c)=5;*word(base)=1;
            pair(base+0x20,ch?alias:r->source);
            pair(base+0x28,ch?r->destination:alias);
            *word(base+0x1c)=544;*word(base+0x34)=2;
            *word(base+0x38)=0;*word(base+0x88)=0x50;
            volatile uint8_t *irq=(void *)(0x20000+0x1000+60*4);
            irq[0]=0;irq[1]=1;
            fence();*word(base+4)=1;
            while(r->acked!=seq) if(r->error) break;
            fence();previous=seq;r->done=seq;continue;
        }
        if(bank!=2) {r->error=6;continue;}
        uint64_t d[16] __attribute__((aligned(16)));
        for(unsigned i=0;i<16;i++) ((volatile uint64_t *)d)[i]=0;
        d[0]=1ULL<<54;d[1]=r->source;d[2]=r->destination;
        d[4]=d[6]=32ULL<<32;d[5]=d[7]=136/8;
        d[10]=d[11]=1|(32ULL<<16)|((uint64_t)(136/8)<<40)|(1ULL<<56);
        npu_dma_cp(d);
        send(r->notify,seq,seq^0x4d420000U);
        while(r->acked!=seq) if(r->error) break;
        fence();previous=seq;r->done=seq;
    }
}
void firmware_main(void) {
    for(unsigned slot=0;slot<DIE_COUNT*6;slot++) {
        *wide(0x7c000000ULL+P6D_PC(slot))=(uint64_t)worker_entry;
        *wide(0x7c000000ULL+P6D_SP(slot))=DDR+0x1000000-(slot%6)*0x10000;
        *wide(0x7c000000ULL+P6D_ARG(slot,0))=slot;
    }
    *wide(0x7c000000ULL+P6D_SUBMIT)=(1ULL<<(DIE_COUNT*6))-1;
    for(unsigned die=0;die<DIE_COUNT;die++) for(unsigned bank=0;bank<6;bank++) {
        volatile struct record *r=(void *)global(die,DDR+RECORD+bank*0x200);
        while(!r->ready) __asm__ volatile("nop");
    }
    fence();*word(CONTROL)=0x50364d42;
    for(;;) __asm__ volatile("nop");
}
