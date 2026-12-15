import "vite/modulepreload-polyfill";
import { createApp } from "vue";
import ReviewDashboard from "@/components/ReviewDashboard.vue";
import { extractDataParams } from "@/util";

const props = extractDataParams("review-dashboard", ["role", "joinProfileId"]);
createApp(ReviewDashboard, props).mount("#review-dashboard");
