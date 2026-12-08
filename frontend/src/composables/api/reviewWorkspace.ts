import { useAxios } from "./axios";

export type ReviewRole = "editor" | "reviewer" | "author";

export type ReviewState =
  | "closed"
  | "certified"
  | "needs_reviewers"
  | "awaiting_replies"
  | "awaiting_feedback"
  | "ready_for_decision"
  | "awaiting_revisions"
  | "invited"
  | "expired"
  | "declined"
  | "feedback_due"
  | "with_author"
  | "submitted"
  | "with_reviewers"
  | "with_editor"
  | "revisions_requested";

export interface ReviewSummary {
  slug: string;
  title: string;
  version: string;
  authorName: string;
  authorUrl: string;
  programmingLanguages: string[];
  modelUrl: string;
  editUrl: string;
  publishUrl: string;
  published: boolean;
  downloadUrl: string;
  status:
    | "awaiting_reviewer_feedback"
    | "awaiting_editor_feedback"
    | "awaiting_author_changes"
    | "complete";
  closed: boolean;
  dateCreated: string;
  lastActivity: string;
  acceptedCount: number;
  pendingCount: number;
  submittedCount: number;
  state: ReviewState;
  statusLabel: string;
  overdue: boolean;
  needsAction: boolean;
}

export interface ReviewListResponse {
  results: ReviewSummary[];
  count: number;
  page: number;
  pages: number;
  queueCounts: Record<"attention" | "inProgress" | "open" | "completed" | "closed" | "all", number>;
}

export interface ThreadEvent {
  id: number;
  dateCreated: string;
  action: string;
  actor: string;
  actorUrl: string | null;
  actorAvatar: string | null;
  subject: string | null;
  subjectUrl: string | null;
  note: string;
  feedback: number | null;
  letter: string;
  editorNote: string;
  message: string;
}

export const criteria = [
  {
    label: "Narrative documentation",
    question:
      "Is there standalone documentation, such as an ODD, that explains how the model works?",
    met: "hasNarrativeDocumentation",
    comments: "narrativeDocumentationComments",
  },
  {
    label: "Clean code",
    question: "Is the code well structured, with meaningful names and comments?",
    met: "hasCleanCode",
    comments: "cleanCodeComments",
  },
  {
    label: "Runnable",
    question: "Can the model be run with a reasonable amount of effort?",
    met: "isRunnable",
    comments: "runnableComments",
  },
] as const;

export interface WorkspaceFeedback {
  id: number;
  dateCreated: string;
  lastModified: string;
  submittedAt: string | null;
  invitation: number;
  isCurrent: boolean;
  reviewerName: string;
  reviewerUrl: string;
  reviewerAvatar: string | null;
  reviewerSubmitted: boolean;
  recommendation: "accept" | "revise" | "";
  hasNarrativeDocumentation: boolean;
  narrativeDocumentationComments: string;
  hasCleanCode: boolean;
  cleanCodeComments: string;
  isRunnable: boolean;
  runnableComments: string;
  privateReviewerNotes: string;
  privateReviewerNotesRaw?: string;
  notesToAuthorRaw?: string;
  privateEditorNotesRaw?: string;
}

export interface OwnInvitation {
  accepted: boolean | null;
  expires: string;
  canReply: boolean;
  feedbackDays: number;
  overdue: boolean;
  draft: number | null;
  editorName: string;
  editorUrl: string;
  editorAvatar: string | null;
  editorEmail: string;
}

export interface ReviewWorkspaceResponse {
  role: ReviewRole;
  review: ReviewSummary;
  events: ThreadEvent[];
  feedback: WorkspaceFeedback[];
  canClose?: boolean;
  canWithdraw?: boolean;
  invitation?: OwnInvitation;
  guidelines?: string;
}

export interface ReviewDecision {
  reason?: string;
  feedbackId?: number | null;
  action: "draft" | "revisions" | "certify" | "close" | "reopen";
  notesToAuthor?: string;
  privateEditorNotes?: string;
}

export type FeedbackForm = Pick<
  WorkspaceFeedback,
  | "recommendation"
  | "hasNarrativeDocumentation"
  | "narrativeDocumentationComments"
  | "hasCleanCode"
  | "cleanCodeComments"
  | "isRunnable"
  | "runnableComments"
> & { privateReviewerNotes: string };

export function useReviewWorkspaceAPI() {
  const { get, post, detailUrl, searchUrl } = useAxios("/reviews/");
  const workspaceUrl = (slug: string, path?: string) =>
    detailUrl(slug, path ? ["workspace", path] : ["workspace"]);
  return {
    list: (params: {
      role: ReviewRole;
      query: string;
      queue: string;
      page: number;
      order_by: string;
    }) => get(searchUrl(params, "/reviews/dashboard/data/")),
    retrieve: (slug: string, role: ReviewRole) => get(searchUrl({ role }, workspaceUrl(slug))),
    decide: (slug: string, payload: ReviewDecision) =>
      post(workspaceUrl(slug, "decision"), payload),
    withdraw: (slug: string) => post(workspaceUrl(slug, "withdraw"), {}),
    reply: (slug: string, accepted: boolean) => post(workspaceUrl(slug, "reply"), { accepted }),
    saveFeedback: (
      slug: string,
      payload: FeedbackForm & { feedbackId: number; reviewerSubmitted: boolean }
    ) => post(workspaceUrl(slug, "feedback"), payload),
  };
}

export function errorText(data: unknown, fallback: string) {
  if (!data || typeof data !== "object") return fallback;
  const messages = Object.values(data)
    .flat()
    .filter(message => message !== null && message !== undefined && message !== "")
    .map(String);
  return messages.join(" ") || fallback;
}

export function requireOk<T>(response: { status: number; data: T }): T {
  if (response.status >= 400) throw new Error(errorText(response.data, ""));
  return response.data;
}

export function errorMessage(err: unknown, fallback: string) {
  return err instanceof Error && err.message ? err.message : fallback;
}
