<template>
  <div ref="root" class="d-flex flex-column" :class="{ 'bg-white p-2': isFullscreen }">
    <div
      class="d-flex flex-wrap align-items-center gap-2 border bg-light px-3 py-2"
      :class="isFullscreen ? 'rounded mb-2' : 'rounded-top border-bottom-0'"
    >
      <span class="text-muted me-auto">
        Running in
        <a href="https://www.netlogoweb.org" target="_blank" rel="noopener">NetLogo Web</a>
      </span>
      <button
        v-if="isFullscreenSupported"
        class="btn btn-outline-secondary"
        data-cy="toggle-fullscreen"
        @click="toggleFullscreen"
      >
        <i
          class="fas me-1"
          :class="isFullscreen ? 'fa-compress' : 'fa-expand'"
          aria-hidden="true"
        ></i>
        {{ isFullscreen ? "Exit Full Screen" : "Full Screen" }}
      </button>
      <button class="btn btn-outline-secondary" data-cy="close-model" @click="emit('close')">
        <i class="fas fa-times me-1" aria-hidden="true"></i>Close
      </button>
    </div>
    <div
      ref="stage"
      class="position-relative border overflow-hidden"
      :class="isFullscreen ? 'rounded' : 'rounded-bottom'"
      :style="stageStyle"
    >
      <iframe
        ref="frame"
        class="netlogo-frame"
        :class="{ invisible: !isLoaded }"
        :style="frameStyle"
        :src="`${runtimeUrl}?disableWorkInProgress&relayIframeEvents=compile-complete`"
        :title="`${title} in NetLogo Web`"
        sandbox="allow-scripts allow-modals allow-downloads"
      ></iframe>
      <div
        v-if="!isLoaded"
        class="position-absolute top-50 start-50 translate-middle text-muted"
        role="status"
      >
        <template v-if="state.serverErrors.length">This model could not be loaded.</template>
        <template v-else>
          <span class="spinner-border spinner-border-sm me-1" aria-hidden="true"></span>
          Loading model&hellip;
        </template>
      </div>
    </div>
    <p v-if="!isFullscreen" class="small text-muted mt-2">
      NetLogo Web can't do everything desktop NetLogo can, such as reading data files. If this model
      doesn't work here, download it and run it in NetLogo.
    </p>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import { useElementSize, useEventListener, useFullscreen } from "@vueuse/core";
import { useAxios } from "@/composables/api";

const props = defineProps<{
  modelUrl: string;
  runtimeUrl: string;
  title: string;
}>();
const emit = defineEmits<{ close: [] }>();

const { state, get } = useAxios();

const root = ref<HTMLElement>();
const stage = ref<HTMLElement>();
const frame = ref<HTMLIFrameElement>();
const { width: stageWidth } = useElementSize(stage);
const {
  isSupported: isFullscreenSupported,
  isFullscreen,
  toggle: toggleFullscreen,
} = useFullscreen(root);
const isLoaded = ref(false);
// natural size of the model, reported by NetLogo Web whenever it changes
const size = ref<{ width: number; height: number }>();

// a failed request is shown through state.serverErrors
const modelRequest = get(props.modelUrl).catch(() => {});
let isModelSent = false;

useEventListener(window, "message", async ({ source, data }: MessageEvent) => {
  if (source !== frame.value?.contentWindow) return;
  if (data?.type === "nlw-resize") {
    // leave room for the margins around the model and a scrollbar
    size.value = { width: data.width + 36, height: data.height + 40 };
  } else if (data?.type === "nlw-notification" && data.event === "compile-complete") {
    // NetLogo Web always compiles a blank model first, and can't take ours until it has
    if (isModelSent) {
      isLoaded.value = true;
      return;
    }
    isModelSent = true;
    await modelRequest;
    if (state.serverErrors.length) return;
    // the frame is sandboxed into an opaque origin, which can only be addressed as "*"
    frame.value?.contentWindow?.postMessage({ type: "nlw-load-model", ...state.data }, "*");
  }
});

// models have a fixed layout that is often wider than the page, so shrink them to fit
const scale = computed(() => (size.value ? Math.min(1, stageWidth.value / size.value.width) : 1));
const stageStyle = computed(() => {
  if (isFullscreen.value) {
    // centered at full size, plus the border
    const width = size.value ? `min(${size.value.width + 2}px, 100%)` : "100%";
    return { flexGrow: 1, alignSelf: "center", width };
  }
  return {
    height:
      isLoaded.value && size.value ? `min(${size.value.height * scale.value}px, 90vh)` : "35vh",
  };
});
const frameStyle = computed(() => ({
  width: `${100 / scale.value}%`,
  height: `${100 / scale.value}%`,
  transform: `scale(${scale.value})`,
}));
</script>

<style scoped>
.netlogo-frame {
  transform-origin: top left;
}
</style>
