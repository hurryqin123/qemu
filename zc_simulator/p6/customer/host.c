/* Internal independent image test. Only INFO/DMA/ATU; never P6_TASK. */
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "p6_ioctl.h"
#include "p6_config.h"
#include "abi.h"
static int devices[CARDS][2];
static struct p6_info info[CARDS][2];
static uint64_t serial[CARDS];
#define REQUIRE(x) do { if (!(x)) { \
    fprintf(stderr,"IMAGE_FAIL line=%u errno=%d\n",__LINE__,errno); exit(1); } } while (0)
static uint64_t global(unsigned die, uint64_t local) {
    return (1ULL << 39) | (uint64_t)die << 40 | local;
}
static void transfer(unsigned card, unsigned ep, uint64_t address,
                     void *buffer, unsigned bytes, int write) {
    uint8_t *p = buffer;
    while (bytes) {
        struct p6_dma dma = { .address=address, .length=bytes>P6_DATA?P6_DATA:bytes, .write=write };
        if (write) memcpy(dma.data,p,dma.length);
        REQUIRE(ioctl(devices[card][ep],P6_DMA,&dma)==0);
        if (!write) memcpy(p,dma.data,dma.length);
        bytes-=dma.length; address+=dma.length; p+=dma.length;
    }
}
static uint64_t read64(unsigned card, uint64_t address) {
    uint64_t value; transfer(card,1,address,&value,8,0); return value;
}
static void wait64(unsigned card, uint64_t address, uint64_t expected) {
    for (unsigned t=0;t<2000;t++) {
        if (read64(card,address)==expected) return;
        usleep(10000);
    }
    fprintf(stderr,"IMAGE_TIMEOUT card=%u address=0x%llx expected=0x%llx actual=0x%llx\n",
            card,(unsigned long long)address,(unsigned long long)expected,
            (unsigned long long)read64(card,address));
    exit(1);
}
static uint8_t *image(const char *path, unsigned *size) {
    FILE *f=fopen(path,"rb"); REQUIRE(f && !fseek(f,0,SEEK_END));
    long n=ftell(f); REQUIRE(n>0 && n<0x100000 && !fseek(f,0,SEEK_SET));
    uint8_t *data=malloc(n); REQUIRE(data && fread(data,1,n,f)==(unsigned long)n);
    fclose(f); *size=n; return data;
}
static void download(unsigned card,unsigned die,uint64_t address,uint8_t *data,unsigned size) {
    uint8_t *actual=malloc(size); REQUIRE(actual);
    transfer(card,die%2,global(die,address),data,size,1);
    transfer(card,1-die%2,global(die,address),actual,size,0);
    REQUIRE(!memcmp(actual,data,size)); free(actual);
}
static void boot(unsigned card,unsigned die,int mcu,uint64_t sequence) {
    struct image_command command={ .sequence=0, .slot=die*6+(mcu?0:2),
        .pc=mcu?IMAGE_MCU:IMAGE_NPU, .sp=mcu?IMAGE_MCU_SP:IMAGE_NPU_SP, .argument=sequence };
    transfer(card,0,IMAGE_COMMAND,&command,sizeof(command),1);
    uint64_t seq=++serial[card];
    transfer(card,0,IMAGE_COMMAND,&seq,8,1);
    wait64(card,IMAGE_COMMAND+40,seq);
    REQUIRE(read64(card,IMAGE_COMMAND+48)==0);
}
static void routes(void) {
    for (unsigned c=0;c<CARDS;c++) for (unsigned ep=0;ep<2;ep++) {
        for (unsigned d=0;d<DIES;d++) {
            struct p6_atu a={.index=d,.inbound=1,
                .base=info[c][ep].bar4+P6_INBOUND_OFFSET+d*P6_WINDOW,
                .target=global(d,IMAGE_DDR+P6_DDR_OFFSET)};
            a.limit=a.base+P6_WINDOW-1;
            REQUIRE(ioctl(devices[c][ep],P6_ATU,&a)==0);
        }
        for(unsigned p=0;p<CARDS;p++) if(p!=c) for(unsigned pe=0;pe<2;pe++) {
            unsigned index=p*2+pe;
            struct p6_atu a={.index=index,
                .base=(3ULL<<39)|(P6_LOW_BASE+index*P6_LOW_STRIDE),
                .target=info[p][pe].bar4+P6_INBOUND_OFFSET};
            a.limit=a.base+DIES*P6_WINDOW-1;
            REQUIRE(ioctl(devices[c][ep],P6_ATU,&a)==0);
        }
    }
}
static void copy(unsigned card,unsigned die,unsigned peer,unsigned target,unsigned ep,uint64_t seq,
                 unsigned build) {
    int external=card!=peer;
    unsigned receiver=external?die:target;
    uint64_t source=global(die,IMAGE_SOURCE);
    uint64_t destination=global(target,IMAGE_DDR+P6_DDR_OFFSET);
    uint64_t cp_dest=external? ((1ULL<<44)|((uint64_t)(die/4)<<42)|(1ULL<<39)|
        (P6_LOW_BASE+(peer*2+ep)*P6_LOW_STRIDE+target*P6_WINDOW)):destination;
    uint8_t expected[608],actual[608];
    for(unsigned i=0;i<sizeof(expected);i++) expected[i]=(i*37+seq*13+card*7)&255;
    transfer(card,0,source,expected+32,544,1);
    memset(actual,0x69,sizeof(actual));
    transfer(peer,ep,destination-32,actual,sizeof(actual),1);
    struct image_record zero={0};
    transfer(card,0,global(receiver,IMAGE_RECORD),&zero,sizeof(zero),1);
    transfer(card,0,global(die,IMAGE_RECORD+0x100),&zero,sizeof(zero),1);
    struct image_config cfg={source,cp_dest,global(receiver,IMAGE_MBOX),544,seq};
    transfer(card,0,global(die,IMAGE_CONFIG),&cfg,sizeof(cfg),1);
    boot(card,receiver,1,seq);
    wait64(card,global(receiver,IMAGE_RECORD),seq);
    boot(card,die,0,seq);
    wait64(card,global(die,IMAGE_RECORD+0x108),seq);
    wait64(card,global(receiver,IMAGE_RECORD+8),seq);
    struct image_record r;
    transfer(card,1,global(receiver,IMAGE_RECORD),&r,sizeof(r),0);
    REQUIRE(r.hart==((receiver<<5)|1) && r.sender==((die<<5)|16) &&
            r.cause==((1ULL<<63)|144) && !r.error && r.build==build);
    transfer(card,1,global(die,IMAGE_RECORD+0x100),&r,sizeof(r),0);
    REQUIRE(r.hart==((die<<5)|16) && !r.error && r.build==build);
    for(unsigned reader=0;reader<2;reader++) {
        transfer(peer,reader,destination-32,actual,sizeof(actual),0);
        REQUIRE(!memcmp(actual+32,expected+32,544));
        for(unsigned i=0;i<32;i++) REQUIRE(actual[i]==0x69 && actual[576+i]==0x69);
    }
    transfer(card,1,source,actual,544,0);
    REQUIRE(!memcmp(actual,expected+32,544));
    printf("IMAGE_CP card=%u die=%u peer=%u target=%u ep=%u sequence=%llu source=0x%llx destination=0x%llx inbound=0x%llx bytes=544 irq=144\n",
           card,die,peer,target,ep,(unsigned long long)seq,(unsigned long long)source,
           (unsigned long long)cp_dest,(unsigned long long)destination);
    /* The image reports completion before its final dispatcher COMPLETE store. */
    usleep(10000);
}
int main(void) {
    setbuf(stdout,NULL);
    for(unsigned c=0;c<CARDS;c++) for(unsigned ep=0;ep<2;ep++) {
        char name[64]; snprintf(name,sizeof(name),"/dev/p6_c%u_e%u",c,ep);
        devices[c][ep]=open(name,O_RDWR); REQUIRE(devices[c][ep]>=0);
        REQUIRE(!ioctl(devices[c][ep],P6_INFO,&info[c][ep]));
        REQUIRE(info[c][ep].card==c && info[c][ep].ep==ep && info[c][ep].dies==DIES);
        printf("IMAGE_EP card=%u ep=%u bar4=0x%llx dma_iova=0x%llx demo_ready=%u\n",c,ep,
               (unsigned long long)info[c][ep].bar4,(unsigned long long)info[c][ep].dma_iova,
               info[c][ep].ready);
        REQUIRE(info[c][ep].ready==0); /* CP demo task queue is disabled. */
    }
    /* Boot monitor READY, not a mandatory customer firmware readiness contract. */
    for(unsigned c=0;c<CARDS;c++) {
        uint64_t ready=0;
        for(unsigned t=0;t<2000;t++) {
            struct p6_dma dma={.address=IMAGE_CONTROL,.length=8};
            if(!ioctl(devices[c][0],P6_DMA,&dma)) memcpy(&ready,dma.data,8);
            if(ready==IMAGE_READY) break;
            usleep(10000);
        }
        REQUIRE(ready==IMAGE_READY);
    }
    routes();
    for(unsigned c=0;c<CARDS;c++) {
        struct image_command bad={.sequence=++serial[c],.slot=DIES*6,
            .pc=IMAGE_MCU,.sp=IMAGE_MCU_SP};
        transfer(c,0,IMAGE_COMMAND,&bad,sizeof(bad),1);
        wait64(c,IMAGE_COMMAND+40,bad.sequence);
        REQUIRE(read64(c,IMAGE_COMMAND+48)==1);
    }
    uint64_t seq=0;
    for(unsigned round=0;round<2;round++) {
        unsigned mcu_size,npu_size;
        uint8_t *mcu=image(round?"/mcu-reload.bin":"/mcu.bin",&mcu_size);
        uint8_t *npu=image(round?"/npu-reload.bin":"/npu.bin",&npu_size);
        for(unsigned c=0;c<CARDS;c++) for(unsigned d=0;d<DIES;d++) {
            download(c,d,IMAGE_MCU,mcu,mcu_size); download(c,d,IMAGE_NPU,npu,npu_size);
        }
        printf("IMAGE_DOWNLOAD round=%u cards=%u dies=%u mcu_bytes=%u npu_bytes=%u readback=1\n",
               round,CARDS,DIES,mcu_size,npu_size);
        for(unsigned c=0;c<CARDS;c++) for(unsigned d=0;d<DIES;d++)
            copy(c,d,c,(d+1)%DIES,d%2,++seq,round+1);
        for(unsigned c=0;c<CARDS;c++) for(unsigned chip=0;chip<DIES/4;chip++)
            for(unsigned ep=0;ep<2;ep++)
                copy(c,chip*4+3,(c+1)%CARDS,DIES-1,ep,++seq,round+1);
        free(mcu); free(npu);
    }
    printf("IMAGE_PASS cards=%u dies=%u copies=%llu reloads=1 task_queue=off\n",CARDS,DIES,
           (unsigned long long)seq);
    return 0;
}
