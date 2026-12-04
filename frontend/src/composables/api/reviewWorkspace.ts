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
  // the release editor, for authors
  editUrl: string;
  publishUrl: string;
  published: boolean;
  // the review archive, until the release is published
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
  // what the review is waiting on, as a key and as words
  state: ReviewState;
  statusLabel: string;
  overdue: boolean;
  // waiting on this user, in the role they see it in
  needsAction: boolean;
}

export interface ReviewListResponse {
  results: ReviewSummary[];
  count: number;
  page: number;
  pages: number;
  // how many reviews matching the search are in each queue
  queueCounts: Record<"attention" | "inProgress" | "open" | "completed" | "closed" | "all", number>;
}

export interface ThreadEvent {
  id: number;
  dateCreated: string;
  action: string;
  // a link to their profile, unless they are anonymous to the author
  actor: string;
  actorUrl: string | null;
  actorAvatar: string | null;
  // the reviewer an invitation went to
  subject: string | null;
  subjectUrl: string | null;
  // the author's summary of changes, or an editor's reason for closing
  note: string;
  // the feedback a submission delivered
  feedback: number | null;
  // the editor's letter to the author and their private notes, as html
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
  lastModified: string;
  submittedAt: string | null;
  invitation: number;
  // each invitation's newest feedback belongs to the current round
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
  // reviewers get their own notes back to edit
  privateReviewerNotesRaw?: string;
  // editors only
  notesToAuthorRaw?: string;
  privateEditorNotesRaw?: string;
}

export interface OwnInvitation {
  accepted: boolean | null;
  expires: string;
  canReply: boolean;
  due: string | null;
  overdue: boolean;
  // the feedback being written this round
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
  // the review criteria, as html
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
