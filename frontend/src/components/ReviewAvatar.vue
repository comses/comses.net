<template>
  <img v-if="src" class="review-avatar" :class="{ 'review-avatar-sm': small }" :src="src" alt="" />
  <span
    v-else
    class="review-avatar"
    :class="{ 'review-avatar-sm': small }"
    :style="{ background: color }"
    aria-hidden="true"
  >
    {{ initials }}
  </span>
</template>

<script setup lang="ts">
import { computed } from "vue";

const props = defineProps<{ name: string; src?: string | null; small?: boolean }>();

const palette = ["#7e57c2", "#d9773a", "#26a69a", "#5b8bd0", "#b85c8a", "#8d7b68", "#6f9a2b"];

const initials = computed(() =>
  (props.name || "?")
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map(part => part[0].toUpperCase())
    .join("")
);

const color = computed(() => {
  const hash = [...(props.name || "")].reduce(
    (sum, char) => (sum * 31 + char.charCodeAt(0)) >>> 0,
    0
  );
  return palette[hash % palette.length];
});
</script>
