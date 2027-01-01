PREFIX ?= arm-none-eabi-
CC = $(PREFIX)gcc
SIZE = $(PREFIX)size
CPU = -mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard
CFLAGS = $(CPU) -std=c11 -O2 -g -Wall -Wextra -ffunction-sections -fdata-sections -MMD -MP
OBJECTS = startup.o main.o firmware.o @CTL@.o
all: firmware.elf
firmware.elf: $(OBJECTS) stm32g474re.ld
	$(CC) $(CPU) -nostartfiles --specs=nosys.specs -Tstm32g474re.ld -Wl,-z,noexecstack,--gc-sections,-Map=firmware.map $(OBJECTS) -lm -o $@
	$(SIZE) $@
%.o: %.c
	$(CC) $(CFLAGS) -c $< -o $@
startup.o: startup.S
	$(CC) $(CPU) -c $< -o $@
ifeq ($(OS),Windows_NT)
clean:
	-cmd /C del /Q $(OBJECTS) $(OBJECTS:.o=.d) firmware.elf firmware.map
else
clean:
	$(RM) $(OBJECTS) $(OBJECTS:.o=.d) firmware.elf firmware.map
endif
-include $(OBJECTS:.o=.d)
.PHONY: all clean
