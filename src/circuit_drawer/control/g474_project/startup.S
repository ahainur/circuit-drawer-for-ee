/* Cortex-M4 reset vector and G474 IRQ numbers per PM0214 and RM0440. */
.syntax unified
.cpu cortex-m4
.thumb
.section .isr_vector,"a",%progbits
.balign 512
.word _estack, Reset_Handler
.rept 13
.word Default_Handler
.endr
.word SysTick_Handler
.rept 18
.word Default_Handler
.endr
.word ADC1_2_IRQHandler
.rept 5
.word Default_Handler
.endr
.word TIM1_BRK_TIM15_IRQHandler
.rept 77
.word Default_Handler
.endr

.section .text.Reset_Handler,"ax",%progbits
.thumb_func
.global Reset_Handler
Reset_Handler:
    ldr r0, =_sidata
    ldr r1, =_sdata
    ldr r2, =_edata
1:  cmp r1, r2
    bcs 2f
    ldr r3, [r0], #4
    str r3, [r1], #4
    b 1b
2:  ldr r1, =_sbss
    ldr r2, =_ebss
    movs r3, #0
3:  cmp r1, r2
    bcs 4f
    str r3, [r1], #4
    b 3b
4:  bl main
    b Default_Handler
.section .note.GNU-stack,"",%progbits
