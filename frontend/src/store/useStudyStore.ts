import { create } from 'zustand'
import {
  patchProfile,
  type ExplanationStyle,
  type QuestionStyle,
} from '../api/curriculum'
import {
  evaluate as apiEvaluate,
  getTree,
  regenerateQuestions as apiRegenerateQuestions,
  regenerateStory as apiRegenerateStory,
  resetProgress,
  type CooldownMode,
  type CourseTree,
  type EvaluateRequest,
  type EvaluateResponse,
  type RegenerateQuestionsResponse,
  type RegenerateStoryResponse,
} from '../api/study'

interface StudyState {
  cooldownMode: CooldownMode
  setCooldownMode: (m: CooldownMode) => void

  explanationStyle: ExplanationStyle
  setExplanationStyle: (s: ExplanationStyle) => void

  questionStyle: QuestionStyle
  setQuestionStyle: (s: QuestionStyle) => void

  tree: CourseTree | null
  status: 'idle' | 'loading' | 'ready' | 'empty'
  selectedNodeId: string | null
  load: (courseId: string) => Promise<void>
  select: (nodeId: string | null) => void
  submit: (nodeId: string, req: Omit<EvaluateRequest, 'cooldown_mode'>) => Promise<EvaluateResponse>
  regenerateNodeStory: (nodeId: string) => Promise<RegenerateStoryResponse>
  regenerateNodeQuestions: (nodeId: string) => Promise<RegenerateQuestionsResponse>
  reset: () => Promise<void>
}

export const useStudyStore = create<StudyState>()((set, get) => ({
  cooldownMode: 'semester',
  setCooldownMode: (cooldownMode) => {
    set({ cooldownMode })
    void patchProfile({ cooldown_mode: cooldownMode }).catch(() => undefined)
  },

  explanationStyle: 'narrative',
  setExplanationStyle: (explanationStyle) => {
    set({ explanationStyle })
    void patchProfile({ explanation_style: explanationStyle }).catch(() => undefined)
  },

  questionStyle: 'direct',
  setQuestionStyle: (questionStyle) => {
    set({ questionStyle })
    void patchProfile({ question_style: questionStyle }).catch(() => undefined)
  },

  tree: null,
  status: 'idle',
  selectedNodeId: null,
  load: async (courseId) => {
    set({ status: 'loading', tree: null, selectedNodeId: null })
    try {
      const tree = await getTree(courseId)
      if (!tree) {
        set({ status: 'empty' })
        return
      }
      const root = tree.nodes.find((n) => n.parent_ids.length === 0) ?? tree.nodes[0]
      set({ tree, status: 'ready', selectedNodeId: root?.id ?? null })
    } catch {
      set({ status: 'empty' })
    }
  },
  select: (selectedNodeId) => set({ selectedNodeId }),
  submit: async (nodeId, req) => {
    const tree = get().tree
    if (!tree) throw new Error('Arbol no cargado')
    const res = await apiEvaluate(tree.course_id, nodeId, { ...req, cooldown_mode: get().cooldownMode })
    const currentTree = get().tree ?? tree
    const upgradedPrompts =
      res.questions_upgraded && Array.isArray(res.updated_eval_prompts) && res.updated_eval_prompts.length > 0
        ? res.updated_eval_prompts
        : null
    set({
      tree: {
        ...currentTree,
        nodes: upgradedPrompts
          ? currentTree.nodes.map((n) => (n.id === nodeId ? { ...n, eval_prompts: upgradedPrompts } : n))
          : currentTree.nodes,
        progress: { ...currentTree.progress, [nodeId]: res.progress },
      },
    })
    if (res.questions_upgraded && !upgradedPrompts) {
      const fresh = await getTree(currentTree.course_id).catch(() => null)
      if (fresh) {
        set({ tree: fresh })
      }
    }
    return res
  },
  regenerateNodeStory: async (nodeId) => {
    const tree = get().tree
    if (!tree) throw new Error('Arbol no cargado')
    const res = await apiRegenerateStory(tree.course_id, nodeId)
    set({
      tree: {
        ...tree,
        nodes: tree.nodes.map((n) => (n.id === nodeId ? { ...n, story_script: res.story_script } : n)),
      },
    })
    return res
  },
  regenerateNodeQuestions: async (nodeId) => {
    const tree = get().tree
    if (!tree) throw new Error('Arbol no cargado')
    const res = await apiRegenerateQuestions(tree.course_id, nodeId)
    set({
      tree: {
        ...tree,
        nodes: tree.nodes.map((n) => (n.id === nodeId ? { ...n, eval_prompts: res.eval_prompts } : n)),
      },
    })
    return res
  },
  reset: async () => {
    const tree = get().tree
    if (!tree) return
    await resetProgress(tree.course_id)
    const fresh = await getTree(tree.course_id)
    if (fresh) set({ tree: fresh })
  },
}))
