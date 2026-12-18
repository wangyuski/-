<script setup lang="ts">
import { computed, ref } from 'vue'

const props = withDefaults(
  defineProps<{
    modelValue: string
    id: string
    label?: string
    disabled?: boolean
    placeholder?: string
  }>(),
  {
    label: '6 位数字 PIN',
    disabled: false,
    placeholder: '请输入 6 位数字 PIN',
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

const inputRef = ref<HTMLInputElement | null>(null)
const focused = ref(false)

const digits = computed(() => {
  const clean = props.modelValue.replace(/\D/g, '').slice(0, 6)
  return Array.from({ length: 6 }, (_, idx) => clean[idx] ?? '')
})

const activeIndex = computed(() => {
  const len = props.modelValue.replace(/\D/g, '').length
  return Math.min(len, 5)
})

function onInput(event: Event): void {
  const target = event.target as HTMLInputElement
  const cleaned = target.value.replace(/\D/g, '').slice(0, 6)
  if (target.value !== cleaned) {
    target.value = cleaned
  }
  emit('update:modelValue', cleaned)
}

function focusInput(): void {
  inputRef.value?.focus()
}
</script>

<template>
  <div class="pin-six-wrap" @click="focusInput">
    <div class="pin-six-boxes" aria-hidden="true">
      <div
        v-for="(digit, idx) in digits"
        :key="idx"
        class="pin-box"
        :class="{
          'pin-box-filled': Boolean(digit),
          'pin-box-active': focused && idx === activeIndex,
        }"
      >
        <span v-if="digit" class="pin-dot" />
      </div>
    </div>
    <input
      :id="id"
      ref="inputRef"
      class="pin-native-input"
      type="password"
      inputmode="numeric"
      pattern="[0-9]*"
      maxlength="6"
      autocomplete="off"
      :aria-label="label"
      :placeholder="placeholder"
      :value="modelValue"
      :disabled="disabled"
      @input="onInput"
      @focus="focused = true"
      @blur="focused = false"
    />
  </div>
</template>

<style scoped>
.pin-six-wrap {
  position: relative;
  width: 100%;
  cursor: text;
}

.pin-six-boxes {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 8px;
  pointer-events: none;
}

.pin-box {
  height: 48px;
  border-radius: 10px;
  border: 1.5px solid #cbd5e1;
  background: #ffffff;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.pin-box-filled {
  border-color: #94a3b8;
  background: #f8fafc;
}

.pin-box-active {
  border-color: var(--primary);
  box-shadow: 0 0 0 3px rgba(29, 78, 216, 0.15);
}

.pin-dot {
  width: 10px;
  height: 10px;
  border-radius: 999px;
  background: var(--text);
}

.pin-native-input {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  opacity: 0;
  border: 0;
  padding: 0;
  margin: 0;
  font-size: 16px;
  cursor: text;
}
</style>
