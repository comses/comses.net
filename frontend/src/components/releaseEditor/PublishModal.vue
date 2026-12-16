<template>
  <button v-if="store.release.live" type="button" :class="`${buttonClass} disabled`">
    <i class="fas fa-share-alt"></i> Published
  </button>
  <button v-else :class="buttonClass" rel="nofollow" @click="publishModal?.show()">
    <i class="fas fa-share-alt"></i> Publish
  </button>
  <BootstrapModal id="publish-modal" title="Publish Release" ref="publishModal" size="lg" centered>
    <template #body>
      <p>
        <b>Please read carefully!</b> <b>Publishing</b> a model release makes it public so anyone
        may view and download it. Once a model release is published, all files associated with the
        release will be <b>frozen</b> and you will not be able to add or remove files to the
        release. You <b>can still edit your model release's metadata</b> after publication. If you
        would like a DOI for your model to support software citation best practices (highly
        recommended!), <a href="/reviews/">request a peer review</a> of your model before publishing
        it so you can address any reviewer concerns that may include changes to the files associated
        with your release.
      </p>
      <p v-if="store.release.importedReleaseSyncState">
        This release will be published with the version label
        <strong>{{ store.release.versionNumber }}</strong
        >.
      </p>
      <p v-else>
        Choose a unique version label for this release. You can use your own scheme, such as
        <code>v2</code> or <code>2026.12</code>. If you need a scheme, we suggest
        <a target="_blank" href="https://semver.org">semantic versioning</a>, such as
        <code>1.0.0</code>. The label is fixed after publication.
      </p>
      <p>
        We also recommend that you include a screenshot or other representative image of your model
        to improve its visibility and discoverability; these images are prominently displayed on our
        front page's featured model gallery, in the model library, and search results.
      </p>
      <form id="publish-form" class="mb-3" @submit="handleSubmit">
        <TextField
          v-if="!store.release.importedReleaseSyncState"
          name="versionNumber"
          label="Version label"
          required
        />
        <FormAlert :validation-errors="Object.values(errors)" :server-errors="serverErrors" />
      </form>
      <div
        v-if="store.release.importedReleaseSyncState && !store.release.reviewStatus"
        class="alert alert-danger my-2"
      >
        <p class="mb-0">
          <i class="fas fa-exclamation-triangle text-danger"></i>
          Model releases cannot be peer reviewed once they have been published.
        </p>
      </div>
      <p class="mb-0">Publishing a release cannot be undone. Proceed?</p>
    </template>
    <template #footer>
      <button type="button" class="btn btn-outline-gray" data-bs-dismiss="modal">Cancel</button>
      <button type="submit" data-cy="publish" class="btn btn-danger" form="publish-form">
        Publish
      </button>
    </template>
  </BootstrapModal>
</template>

<script setup lang="ts">
import * as yup from "yup";
import { onMounted, ref, watch } from "vue";
import type Modal from "bootstrap/js/dist/modal";
import BootstrapModal from "@/components/BootstrapModal.vue";
import TextField from "@/components/form/TextField.vue";
import FormAlert from "@/components/form/FormAlert.vue";
import { useForm } from "@/composables/form";
import { useReleaseEditorAPI } from "@/composables/api";
import { useReleaseEditorStore } from "@/stores/releaseEditor";

const props = defineProps<{
  buttonClass: string;
  show: boolean;
}>();

const store = useReleaseEditorStore();

const publishModal = ref<Modal>();

const schema = yup.object().shape({
  versionNumber: yup
    .string()
    .required()
    .test("no-surrounding-whitespace", "Remove whitespace around the version label.", value => {
      return value === value?.trim();
    }),
});
type PublishFields = yup.InferType<typeof schema>;

const { serverErrors, publish, detailUrl } = useReleaseEditorAPI();

const { errors, handleSubmit, values, setValues } = useForm<PublishFields>({
  schema,
  initialValues: {},
  onSubmit: async () => {
    await publish(store.identifier, store.release.versionNumber, values);
    if (serverErrors.value.length === 0) {
      window.location.href = detailUrl(store.identifier, values.versionNumber!);
    }
  },
});

onMounted(() => {
  if (props.show) {
    publishModal.value?.show();
  }
  if (store.isInitialized) {
    setValues({ versionNumber: store.release.versionNumber });
  }
});

watch(
  () => store.isInitialized,
  () => {
    setValues({ versionNumber: store.release.versionNumber });
  }
);
</script>
