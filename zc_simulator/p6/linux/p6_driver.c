// SPDX-License-Identifier: GPL-2.0-or-later
/* Internal local P6 lab driver; polling completion plus MSI-X accounting. */
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/miscdevice.h>
#include <linux/fs.h>
#include <linux/uaccess.h>
#include <linux/dma-mapping.h>
#include <linux/interrupt.h>
#include <linux/iopoll.h>
#include <linux/mutex.h>
#include <linux/jiffies.h>
#include <linux/delay.h>
#include "p6_ioctl.h"

struct p6_dev {
    struct pci_dev *pci;
    struct miscdevice misc;
    struct mutex lock;
    void __iomem *regs;
    void *data;
    dma_addr_t dma;
    atomic64_t irqs;
    char name[40];
};

static void reg64(struct p6_dev *d, unsigned int off, u64 value)
{
    writel(value, d->regs + off);
    writel(value >> 32, d->regs + off + 4);
}

static irqreturn_t p6_irq(int irq, void *opaque)
{
    struct p6_dev *d = opaque;

    atomic64_inc(&d->irqs);
    return IRQ_HANDLED;
}

static u64 task_limit(struct p6_dev *d)
{
    u64 limit = readl(d->regs + 0x480) | (u64)readl(d->regs + 0x484) << 32;

    return limit ? limit : readl(d->regs + 0x47c);
}

static u64 task_progress(struct p6_dev *d)
{
    u32 high, low, again;

    do {
        high = readl(d->regs + 0x48c);
        low = readl(d->regs + 0x488);
        again = readl(d->regs + 0x48c);
    } while (high != again);
    return (u64)high << 32 | low;
}

static int task_wait(struct p6_dev *d, u32 *state)
{
    unsigned long deadline = jiffies + msecs_to_jiffies(125000);
    u64 progress = 0;

    for (;;) {
        u64 observed;

        *state = readl(d->regs + 0x44c);
        if (*state)
            return 0;
        observed = task_progress(d);
        if (observed != progress) {
            progress = observed;
            deadline = jiffies + msecs_to_jiffies(125000);
        }
        if (time_after_eq(jiffies, deadline))
            return -ETIMEDOUT;
        usleep_range(1000, 2000);
    }
}

static long p6_ioctl(struct file *file, unsigned int command, unsigned long arg)
{
    struct p6_dev *d = container_of(file->private_data, struct p6_dev, misc);
    void __user *user = (void __user *)arg;
    u32 state;
    int rc = 0;

    if (mutex_lock_interruptible(&d->lock))
        return -ERESTARTSYS;
    switch (command) {
    case P6_INFO: {
        struct p6_info info = {
            .card = readl(d->regs + 0x10), .ep = readl(d->regs + 0x14),
            .dies = readl(d->regs + 0x18), .ready = readl(d->regs + 0x408),
            .task_max_bytes = readl(d->regs + 0x47c),
            .task_max_bytes64 = task_limit(d),
            .bar4 = pci_resource_start(d->pci, 4),
            .bar4_size = pci_resource_len(d->pci, 4),
            .irqs = atomic64_read(&d->irqs),
            .dma_iova = d->dma,
        };
        if (copy_to_user(user, &info, sizeof(info)))
            rc = -EFAULT;
        break;
    }
    case P6_DMA: {
        struct p6_dma *dma = memdup_user(user, sizeof(*dma));

        if (IS_ERR(dma)) {
            rc = PTR_ERR(dma);
            break;
        }
        if (!dma->length || dma->length > P6_DATA || dma->write > 1) {
            rc = -EINVAL;
            goto dma_out;
        }
        if (dma->write)
            memcpy(d->data, dma->data, dma->length);
        dma_wmb();
        /* Same HDMA v0 registers as P5: odd channel reads Host memory. */
        unsigned channel = dma->write ? 1 : 0;
        unsigned base = 0x380000 + channel * 0x100;
        if (readl(d->regs + base + 0x80) == 1) {
            rc = -EBUSY;
            goto dma_out;
        }
        writel(5, d->regs + base + 0x8c);
        writel(1, d->regs + base);
        reg64(d, base + 0x20, dma->write ? d->dma : dma->address);
        reg64(d, base + 0x28, dma->write ? dma->address : d->dma);
        writel(dma->length, d->regs + base + 0x1c);
        writel(0x202, d->regs + base + 0x34); /* direct PCIe address */
        writel(0, d->regs + base + 0x38);
        writel(0x50, d->regs + base + 0x88);
        writel(1, d->regs + base + 4);
        rc = readl_poll_timeout(d->regs + base + 0x80, state, state != 1,
                               1000, 5000000);
        if (!rc && (state != 3 || readl(d->regs + base + 0x84) != 1 ||
                    readl(d->regs + base + 0x1c)))
            rc = -EIO;
        if (rc == -ETIMEDOUT) {
            /* Stop before the coherent buffer can be reused by another call. */
            writel(0, d->regs + base);
            readl(d->regs + base + 0x80);
        }
        writel(5, d->regs + base + 0x8c);
        if (!rc && !dma->write) {
            dma_rmb();
            memcpy(dma->data, d->data, dma->length);
            if (copy_to_user(user, dma, sizeof(*dma)))
                rc = -EFAULT;
        }
dma_out:
        kfree(dma);
        break;
    }
    case P6_ATU: {
        struct p6_atu atu;
        void __iomem *r;

        if (copy_from_user(&atu, user, sizeof(atu))) {
            rc = -EFAULT;
            break;
        }
        if (atu.index >= 32 || atu.inbound > 1 || atu.base > atu.limit ||
            atu.target > U64_MAX - (atu.limit - atu.base)) {
            rc = -EINVAL;
            break;
        }
        r = d->regs + 0x300000 + atu.index * 0x200 + atu.inbound * 0x100;
        writel(0, r + 4);
        writel(0x2000, r);
        writel(atu.base, r + 8);
        writel(atu.base >> 32, r + 12);
        writel(atu.limit, r + 16);
        writel(atu.target, r + 20);
        writel(atu.target >> 32, r + 24);
        writel(0, r + 28);
        writel(atu.limit >> 32, r + 32);
        writel(0x80000000, r + 4);
        break;
    }
    case P6_TASK: {
        struct p6_task task;
        u32 card_epoch = readl(d->regs + 0x1c);
        u32 ep_epoch = readl(d->regs + 0x20);

        if (copy_from_user(&task, user, sizeof(task))) {
            rc = -EFAULT;
            break;
        }
        if (!task.bytes || task.bytes > task_limit(d) ||
            task.bytes / 4 > U32_MAX || task.bytes % 32) {
            rc = -EINVAL;
            break;
        }
        if (readl(d->regs + 0x444) != 1) {
            rc = -EBUSY;
            break;
        }
        task.sequence = readl(d->regs + 0x478) + 1;
        reg64(d, 0x418, task.mask);
        reg64(d, 0x420, task.source);
        reg64(d, 0x428, task.dest);
        reg64(d, 0x438, 0);
        writel(task.id, d->regs + 0x410);
        writel(2, d->regs + 0x414);
        writel(task.bytes / 4, d->regs + 0x430);
        writel(0, d->regs + 0x434);
        writel(0, d->regs + 0x40c);
        writel(1, d->regs + 0x440);
        if (readl(d->regs + 0x40c)) {
            rc = -EINVAL;
            break;
        }
        rc = task_wait(d, &state);
        if (rc)
            break;
        task.status = readl(d->regs + 0x454);
        if (readl(d->regs + 0x450) != task.id ||
            readl(d->regs + 0x464) != task.sequence ||
            readl(d->regs + 0x45c) != card_epoch ||
            readl(d->regs + 0x460) != ep_epoch ||
            readl(d->regs + 0x458) || task.status != 2) {
            rc = -EIO;
            break;
        }
        writel(task.sequence, d->regs + 0x470);
        if (copy_to_user(user, &task, sizeof(task)))
            rc = -EFAULT;
        break;
    }
    default:
        rc = -ENOTTY;
    }
    mutex_unlock(&d->lock);
    return rc;
}

static const struct file_operations p6_fops = {
    .owner = THIS_MODULE, .unlocked_ioctl = p6_ioctl,
};

static int p6_probe(struct pci_dev *pci, const struct pci_device_id *id)
{
    struct p6_dev *d;
    int rc;

    rc = pcim_enable_device(pci);
    if (rc)
        return rc;
    rc = dma_set_mask_and_coherent(&pci->dev, DMA_BIT_MASK(64));
    if (rc)
        return rc;
    d = devm_kzalloc(&pci->dev, sizeof(*d), GFP_KERNEL);
    if (!d)
        return -ENOMEM;
    d->pci = pci;
    mutex_init(&d->lock);
    rc = pcim_iomap_regions(pci, BIT(0), "p6-lab");
    if (rc)
        return rc;
    d->regs = pcim_iomap_table(pci)[0];
    if (readl(d->regs) != 0x5a435036)
        return -ENODEV;
    d->data = dmam_alloc_coherent(&pci->dev, P6_DATA, &d->dma, GFP_KERNEL);
    if (!d->data)
        return -ENOMEM;
    pci_set_master(pci);
    rc = pci_alloc_irq_vectors(pci, 1, 1, PCI_IRQ_MSIX);
    if (rc < 0)
        return rc;
    rc = request_irq(pci_irq_vector(pci, 0), p6_irq, 0, "p6-lab", d);
    if (rc)
        goto free_vectors;
    snprintf(d->name, sizeof(d->name), "p6_c%u_e%u", readl(d->regs + 0x10),
             readl(d->regs + 0x14));
    d->misc.minor = MISC_DYNAMIC_MINOR;
    d->misc.name = d->name;
    d->misc.fops = &p6_fops;
    d->misc.parent = &pci->dev;
    d->misc.mode = 0600;
    rc = misc_register(&d->misc);
    if (rc)
        goto free_irq;
    pci_set_drvdata(pci, d);
    dev_info(&pci->dev, "%s card=%u ep=%u BAR4=%pa size=%pa\n", d->name,
             readl(d->regs + 0x10), readl(d->regs + 0x14),
             &pci->resource[4].start, &(resource_size_t){pci_resource_len(pci, 4)});
    return 0;
free_irq:
    free_irq(pci_irq_vector(pci, 0), d);
free_vectors:
    pci_free_irq_vectors(pci);
    return rc;
}

static void p6_remove(struct pci_dev *pci)
{
    struct p6_dev *d = pci_get_drvdata(pci);

    misc_deregister(&d->misc);
    free_irq(pci_irq_vector(pci, 0), d);
    pci_free_irq_vectors(pci);
}

static const struct pci_device_id p6_ids[] = {
    { PCI_DEVICE(0x16c3, 0xabce) }, { }
};
MODULE_DEVICE_TABLE(pci, p6_ids);
static struct pci_driver p6_driver = {
    .name = "p6-lab", .id_table = p6_ids, .probe = p6_probe, .remove = p6_remove,
};
module_pci_driver(p6_driver);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Internal local P6 CP lab driver");
