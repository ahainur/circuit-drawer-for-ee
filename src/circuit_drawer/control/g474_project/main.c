#include "board.h"
#include "registers.h"

static volatile uint32_t last_sample;
static bool primed, driving;

/* Boot from reset on HSI16. Enable the M4F before running generated C. */
static void clock_init(void)
{
    SCB_CPACR |= 15u << 20;
    __asm volatile ("dsb\n isb" ::: "memory");
    DEMCR |= BIT(24);
    DWT_CTRL |= 1u;
    RCC_APB1ENR1 |= BIT(28);
    (void)RCC_APB1ENR1;
    PWR(0x00) = (PWR(0x00) & ~(3u << 9)) | BIT(9);  /* Range 1 */
    PWR(0x80) &= ~BIT(8);                            /* Range 1 boost */
    while (PWR(0x14) & BIT(10)) {}
    FLASH_ACR = (FLASH_ACR & ~15u) | 4u | BIT(8) | BIT(9) | BIT(10);
    while ((FLASH_ACR & 15u) != 4u) {}
    RCC_PLLCFGR = 2u | (3u << 4) | (85u << 8) | BIT(24); /* HSI /4 x85 /2 */
    RCC_CR |= BIT(24);
    while (!(RCC_CR & BIT(25))) {}
    RCC_CFGR = (RCC_CFGR & ~0xf3u) | (8u << 4) | 3u;
    while ((RCC_CFGR & 12u) != 12u) {}
    uint32_t start = CYCLES;
    while (CYCLES - start < 170u) {}                  /* >1 us at HCLK/2 */
    RCC_CFGR &= ~(15u << 4);
}

static void delay_us(unsigned us)
{
    uint32_t start = CYCLES;
    while (CYCLES - start < us * (SYSCLK_HZ / 1000000u)) {}
}

static void tim_pin(uintptr_t port, unsigned pin, unsigned af)
{
    unsigned shift = (pin % 8u) * 4u;
    GPIO_AFR(port, pin) = (GPIO_AFR(port, pin) & ~(15u << shift)) | (af << shift);
    GPIO_OSPEEDR(port) |= 2u << (2u * pin);
    GPIO_MODER(port) = (GPIO_MODER(port) & ~(3u << (2u * pin))) | (2u << (2u * pin));
}

static void protections_init(void)
{
    /* MODE=011: unbuffered, internal connection only. HFSEL=10 at 170 MHz. */
    for (unsigned i = 0; i < TRIP_COUNT; ++i) {
        const Trip *t = &trips[i];
        unsigned shift = (t->channel - 1u) * 16u;
        DAC_MCR(t->dac) |= (2u << 14) | (3u << shift);
        DAC_DATA(t->dac, t->channel) = t->code;
        DAC_CR(t->dac) |= BIT(shift);
    }
    delay_us(20);
    for (unsigned i = 0; i < TRIP_COUNT; ++i) {
        const Trip *t = &trips[i];
        COMP_CSR(t->comp) = (t->select << 4) | (t->low ? BIT(15) : 0u) | BIT(0);
        TIM_AF1 |= BIT(t->comp);   /* active-high COMP outputs OR into BRK */
    }
    delay_us(20);
}

static void timer_init(void)
{
    TIM_ARR = PERIOD_TICKS - 1u;
    /* PWM1+preload for CH1..3, PWM2 on internal CH4: one rising edge at mid-period. */
    TIM_CCMR1 = 0x6868u;
    TIM_CCMR2 = 0x7868u;
    TIM_CCR(4) = PERIOD_TICKS / 2u;
    TIM_CR2 = 7u << 20;           /* TRGO2 = OC4REF */
    TIM_BDTR = DTG | BIT(10) | BIT(11) | BIT(12) | BIT(13); /* OSSI/R, BKE, BKP; AOE=0 */
    /* Exercise break with all channel pins disconnected. A live comparator also holds MOE low. */
    TIM_BDTR |= MAIN_OUTPUT;
    TIM_EGR = BIT(7);
    delay_us(1);
    if ((TIM_BDTR & MAIN_OUTPUT) || !(TIM_SR & BREAK_FLAG)) {
        TIM_BDTR &= ~MAIN_OUTPUT;
        fw_fault();
        return;  /* leave every timer pin disconnected */
    }
    TIM_SR = 0;
    for (unsigned i = 0; i < OUTPUT_COUNT; ++i) {
        unsigned ch = outputs[i].channel;
        TIM_CCER |= BIT(4u * (ch - 1u));
        if (outputs[i].complementary) TIM_CCER |= BIT(4u * (ch - 1u) + 2u);
        tim_pin(GPIOA, 7u + ch, 6);
        if (outputs[i].complementary) tim_pin(GPIOB, 12u + ch, ch == 3 ? 4u : 6u);
    }
    TIM_CR1 = BIT(7);             /* ARR preload, edge-aligned upcounter */
    TIM_EGR = UPDATE;
}

static void adc_init(void)
{
    ADC_CCR = 3u << 16;           /* synchronous HCLK/4 = 42.5 MHz */
    ADC_CR &= ~BIT(29);
    ADC_CR |= BIT(28);             /* leave deep power-down, ADC regulator on */
    delay_us(25);
    ADC_CR |= BIT(31);
    while (ADC_CR & BIT(31)) {}
    delay_us(1);
    ADC_CFGR = BIT(31);           /* fixed injected context, no queue */
    uint32_t seq = SENSOR_COUNT - 1u;
    for (unsigned i = 0; i < SENSOR_COUNT; ++i) {
        unsigned ch = sensors[i].channel;
        ADC_SMPR(ch) |= sensors[i].sample_code << (3u * (ch % 10u));
        seq |= ch << (9u + 6u * i);
    }
    ADC_JSQR = seq | (8u << 2) | BIT(7); /* TIM1_TRGO2 rising */
    ADC_ISR = BIT(0);
    ADC_CR |= BIT(0);
    while (!(ADC_ISR & BIT(0))) {}
    ADC_ISR = END_INJECTED;
    ADC_IER = END_INJECTED;
    NVIC_ISER = BIT(18);           /* ADC1_2_IRQn */
    ADC_CR |= BIT(3);              /* arm injected external trigger */
}

void TIM1_BRK_TIM15_IRQHandler(void)
{
    /* MOE was already cleared by hardware. Leave BIF sticky until NRST. */
    TIM_DIER &= ~BIT(7);
    TIM_BDTR &= ~MAIN_OUTPUT;
    fw_fault();
}

void ADC1_2_IRQHandler(void)
{
    if (!(ADC_ISR & END_INJECTED)) return;
    uint32_t entered = CYCLES;
    ADC_ISR = END_INJECTED;
    uint16_t raw[SENSOR_COUNT];
    for (unsigned i = 0; i < SENSOR_COUNT; ++i) raw[i] = (uint16_t)ADC_JDR(i);
    last_sample = entered;
    fw_sample(raw, (GPIO_IDR(GPIOC) & BIT(6)) != 0, (TIM_SR & BREAK_FLAG) != 0);
    if (CYCLES - entered >= PERIOD_TICKS || (ADC_ISR & END_INJECTED)) fw_fault();
    if (!fw.enable) {
        TIM_BDTR &= ~MAIN_OUTPUT;
        primed = driving = false;
        return;
    }
    for (unsigned i = 0; i < OUTPUT_COUNT; ++i)
        TIM_CCR(outputs[i].channel) = (uint32_t)(fw.duty[i] * PERIOD_TICKS + 0.5f);
    /* Wait for the first compare preload to transfer before enabling either gate. */
    if (!primed) {
        TIM_SR = ~UPDATE;
        primed = true;
    } else if (!driving && (TIM_SR & UPDATE) && !(TIM_SR & BREAK_FLAG)) {
        TIM_BDTR |= MAIN_OUTPUT;
        driving = true;
    }
    if (TIM_SR & BREAK_FLAG) {
        TIM_BDTR &= ~MAIN_OUTPUT;
        fw_fault();
    }
}

/* Comparator break remains asynchronous even if software or ADC triggering stalls. */
void SysTick_Handler(void)
{
    if (CYCLES - last_sample > SYSCLK_HZ / 1000u) TIM_EGR = BIT(7);
}

int main(void)
{
    clock_init();
    fw_init();
    RCC_AHB2ENR |= 7u | BIT(13) | BIT(16) | BIT(18); /* GPIO A/B/C, ADC12, DAC1/3 */
    RCC_APB2ENR |= BIT(0) | BIT(11);                 /* SYSCFG/COMP, TIM1 */
    (void)RCC_APB2ENR;
    /* ADC/COMP pins reset to analog mode. PC6 ARM needs a fresh low->high after reset. */
    GPIO_MODER(GPIOC) &= ~(3u << 12);
    GPIO_PUPDR(GPIOC) = (GPIO_PUPDR(GPIOC) & ~(3u << 12)) | (2u << 12);
    protections_init();
    timer_init();
    if (fw.mode == FAULT) for (;;) {}
    NVIC_ISER = BIT(24);
    TIM_DIER = BIT(7);
    adc_init();
    last_sample = CYCLES;
    SYSTICK_LOAD = SYSCLK_HZ / 1000u - 1u;
    SYSTICK_VAL = 0;
    SYSTICK_CTRL = 7u;
    TIM_CR1 |= BIT(0);
    for (;;) __asm volatile ("wfi");
}

void Default_Handler(void)
{
    /* Hardware break also latches off for unexpected interrupts and core faults. */
    TIM_EGR = BIT(7);
    for (;;) {}
}
