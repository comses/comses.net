<template>
  <div
    v-if="armed"
    class="btn-group"
    :class="$attrs.class"
    :style="$attrs.style as any"
    role="group"
    @keydown.esc="cancel"
  >
    <button type="button" class="btn btn-outline-gray" :class="{ 'btn-sm': small }" @click="cancel">
      Cancel
    </button>
    <button
      ref="confirmButton"
      type="button"
      class="btn"
      :class="[confirmVariant, { 'btn-sm': small }]"
      :title="title"
      :disabled="disabled"
      @click="confirm"
    >
      {{ confirmLabel }}
    </button>
  </div>
  <button
    v-else
    ref="triggerButton"
    type="button"
    class="btn"
    :class="[variant, { 'btn-sm': small }, $attrs.class]"
    :style="$attrs.style as any"
    :title="title"
    :disabled="disabled"
    @click="arm"
  >
    <slot />
  </button>
</template>

<script setup lang="ts">
import { nextTick, ref } from "vue";

// once clicked, the button splits into cancel and the action itself

defineOptions({ inheritAttrs: false });

withDefaults(
  defineProps<{
    confirmLabel: string;
    variant?: string;
    title?: string;
    confirmVariant?: string;
    small?: boolean;
    disabled?: boolean;
  }>(),
  { variant: "btn-outline-gray", confirmVariant: "btn-primary" }
);
const emit = defineEmits<{ confirm: [] }>();

const armed = ref(false);
const confirmButton = ref<HTMLButtonElement | null>(null);
const triggerButton = ref<HTMLButtonElement | null>(null);

async function arm() {
  armed.value = true;
  await nextTick();
  confirmButton.value?.focus();
}
async function cancel() {
  armed.value = false;
  await nextTick();
  triggerButton.value?.focus();
}
function confirm() {
  armed.value = false;
  emit("confirm");
}
</script>
