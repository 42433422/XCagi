<template>
<section class="private-mod-center" aria-label="客户定制对接中心">
  <header class="private-mod-center__header">
    <div>
      <div class="private-mod-center__eyebrow">客户定制交付</div>
      <h3>定制对接中心</h3>
      <p>模块轨与员工轨分开推进。每个节点是一条有先后约束的流程： 制作 → 测试 → 验收 → 交付；不通过只能转返工，不能跨阶段跳跃。</p>
    </div>
    <button type="button" class="private-mod-center__refresh" :disabled="loading || updating" @click="loadDelivery">
      {{ loading ? '同步中…' : '刷新私有状态' }}
    </button>
  </header>

  <div v-if="error" class="private-mod-center__notice private-mod-center__notice--error" role="alert">{{ error }}</div>
  <div v-else-if="remoteError" class="private-mod-center__notice private-mod-center__notice--muted">
    私有版本检查暂不可用：{{ remoteError }}
  </div>
  <div v-if="requestError" class="private-mod-center__notice private-mod-center__notice--muted">
    定制工单同步暂不可用：{{ requestError }}
  </div>

  <p v-if="solutionError" role="alert">{{ solutionError }}</p>
  <article v-for="plan in linkedPlans" :key="plan.order" class="private-mod-request">
    <h4>定制对接 · {{ plan.order }}</h4>
    <ul><li v-for="name in plan.items" :key="name">{{ name }}</li></ul>
    <template v-if="plan.ticket">
      <p>工单 {{ plan.ticket.ticket_no }} · {{ customOf(plan.ticket).stage_label || '开发进度待确认' }}</p>
      <p v-if="customOf(plan.ticket).commerce_blockers?.length">待补齐 · {{ customOf(plan.ticket).commerce_blockers.join('、') }}</p>
      <p v-if="customOf(plan.ticket).gate_ok === false">{{ customOf(plan.ticket).gate_message }}</p>
    </template>
    <template v-else-if="!requestError">
      <p>待确认开发进度 · 缺少定制交付工单{{ plan.acceptance ? '' : '、验收标准' }}</p>
      <button type="button" :disabled="submittingRequest" @click="preparePlan(plan)">补充交付需求</button>
    </template>
    <p v-if="plan.acceptance">验收标准 · {{ plan.acceptance }}</p>
  </article>
  <section class="private-mod-intake" aria-label="发起客户定制">
    <header class="private-mod-intake__header">
      <div>
        <span class="private-mod-track__kicker">定制入口</span>
        <h4>说明你要的模块或员工</h4>
        <p>提交后可看报价和进度。运行与业务验证通过才算交付。</p>
      </div>
      <button type="button" class="private-mod-intake__toggle" @click="requestForm.open = !requestForm.open">
        {{ requestForm.open ? '收起' : '发起定制' }}
      </button>
    </header>
    <form v-if="requestForm.open" class="private-mod-intake__form" @submit.prevent="submitCustomRequest">
      <fieldset class="private-mod-intake__kinds">
        <legend>交付类型</legend>
        <label v-for="item in requestKinds" :key="item.id" :data-active="requestForm.kind === item.id">
          <input v-model="requestForm.kind" type="radio" name="custom-kind" :value="item.id" />
          <strong>{{ item.label }}</strong>
          <small>{{ item.summary }}</small>
        </label>
      </fieldset>
      <div class="private-mod-intake__grid">
        <label>
          <span>需求名称</span>
          <input v-model="requestForm.title" maxlength="128" required placeholder="例如：销售合同审核模块" />
        </label>
        <label>
          <span>期望 ID（可选）</span>
          <input v-model="requestForm.suggestedId" maxlength="64" placeholder="sales-contract-review" />
        </label>
      </div>
      <label v-if="versionedMainAvailable">
        <input v-model="versionedMain" type="checkbox" />
        使用已入主线的太阳鸟考勤转换私有 Mod（模块交付，不重新生成源码）
      </label>
      <label>
        <span>需求说明</span>
        <textarea
          v-model="requestForm.requirements"
          rows="5"
          maxlength="12000"
          required
          placeholder="输入使用人、输入数据、处理规则、输出结果以及异常处理……"
        />
      </label>
      <label>
        <span>验收标准</span>
        <textarea
          v-model="requestForm.acceptanceCriteria"
          rows="3"
          maxlength="6000"
          required
          placeholder="例如：用 20 份历史合同测试，金额/甲乙方/日期提取准确率≥95%，错误可定位并返工。"
        />
      </label>
      <footer>
        <span>工单、生产运行、验收与安装回执会绑定在同一条交付记录上。</span>
        <button type="submit" class="private-mod-center__update" :disabled="submittingRequest">
          {{ submittingRequest ? '正在受理…' : '提交定制需求' }}
        </button>
      </footer>
    </form>
  </section>

  <section v-if="requests.length" class="private-mod-requests" aria-label="定制交付工单">
    <header class="private-mod-requests__header">
      <div>
        <span class="private-mod-track__kicker">交付进度</span>
        <h4>我的定制生产</h4>
      </div>
      <span>{{ requests.length }} 条</span>
    </header>
    <article v-for="item in requests" :key="item.id" class="private-mod-request" :data-stage="customOf(item).stage">
      <header>
        <div>
          <div class="private-mod-request__meta">
            <code>{{ item.ticket_no }}</code>
            <span>{{ kindLabel(customOf(item).kind) }}</span>
          </div>
          <h5>{{ item.title }}</h5>
        </div>
        <span class="private-mod-request__stage">{{ customOf(item).stage_label }}</span>
      </header>
      <p>{{ item.summary }}</p>
      <PrivateRecordingMaterialPanel v-if="!account.impersonatingMarketUserId" :ticket-id="item.id" />
      <PrivateDesktopQuotePanel v-if="!account.impersonatingMarketUserId" :ticket="item" :disabled="!!requestBusy" @changed="loadDelivery" />
      <ol v-if="latestRun(item)?.steps?.length" class="private-mod-request__steps">
        <li v-for="step in latestRun(item).steps" :key="step.id" :data-status="step.status">
          <span>{{ step.label }}</span>
          <small>{{ stepMessage(step) }}</small>
        </li>
      </ol>
      <div v-if="latestRun(item)?.error" class="private-mod-request__problem">生产失败：{{ latestRun(item).error }}</div>
      <div v-else-if="customOf(item).gate_message" class="private-mod-request__gate" :data-ok="customOf(item).gate_ok">
        {{ customOf(item).gate_message }}
      </div>
      <div v-for="artifact in customOf(item).artifacts" :key="`source:${item.id}:${artifact.id}`" class="private-mod-request__meta">
        <small v-if="artifact.source_mode === 'versioned_main'">
          主线 {{ artifact.source_git_sha }} · 源树 {{ artifact.source_git_tree }} · 源 SHA256 {{ artifact.source_sha256 }} · 签包 SHA256 {{ artifact.package_sha256 }}
        </small>
      </div>

      <div v-if="customOf(item).stage === 'acceptance'" class="private-mod-request__actions">
        <button type="button" class="private-mod-center__update" :disabled="!!requestBusy" @click="decideRequest(item, 'accept')">
          {{ requestBusy === `accept:${item.id}` ? '确认中…' : '确认验收' }}
        </button>
        <button
          type="button"
          class="private-mod-node__action private-mod-node__action--rework"
          :disabled="!!requestBusy"
          @click="toggleRequestRework(item)"
        >
          验收不通过
        </button>
      </div>
      <div v-if="customOf(item).stage === 'rework' || reworkRequestId === item.id" class="private-mod-request__rework">
        <label v-if="versionedMainAvailable && customOf(item).kind === 'module' && customOf(item).suggested_id === 'sunbird-attendance-custom'">
          <input v-model="requestMainSource[item.id]" type="checkbox" />使用已入主线的太阳鸟考勤转换 Mod 在本工单返工
        </label>
        <textarea
          v-model="requestReworkNotes[item.id]"
          rows="3"
          maxlength="4000"
          placeholder="说明不符合验收标准的地方，生产员工会带着意见重做。"
        />
        <button
          type="button"
          class="private-mod-node__action private-mod-node__action--rework"
          :disabled="!!requestBusy"
          @click="decideRequest(item, 'rework')"
        >
          {{ requestBusy === `rework:${item.id}` ? '启动返工…' : '提交返工' }}
        </button>
      </div>
      <div v-if="customOf(item).stage === 'delivering'" class="private-mod-request__delivery">
        <div>验收已通过。安装后会自动验证运行与业务结果，通过后结案。</div>
        <button
          v-for="artifact in customOf(item).artifacts"
          :key="`${item.id}:${artifact.kind}:${artifact.id}`"
          type="button"
          class="private-mod-center__update"
          :disabled="!!requestBusy"
          @click="installRequestArtifact(item, artifact)"
        >
          {{ requestBusy === `install:${item.id}:${artifact.kind}:${artifact.id}` ? '安装中…' : `安装${artifact.kind === 'employee' || artifact.source_artifact_kind === 'employee' ? ' AI 员工' : '私有 Mod'} · ${artifact.name || artifact.id}` }}
        </button>
      </div>
      <div v-if="customOf(item).stage === 'delivered'" class="private-mod-request__delivered">运行与业务验证已通过，交付回执已写入。</div>
    </article>
  </section>

  <div v-if="loading && !projects.length" class="private-mod-center__empty">正在读取客户私有 Mod…</div>
  <div v-else-if="!projects.length" class="private-mod-center__empty">当前还没有已安装的客户私有 Mod；可以从上方发起第一个定制。</div>

  <div v-else class="private-mod-center__projects">
    <article v-for="project in projects" :key="project.mod_id" class="private-mod-project">
      <header class="private-mod-project__header">
        <div>
          <h4>{{ project.name }}</h4>
          <div class="private-mod-project__meta">
            <code>{{ project.mod_id }}</code>
            <span v-if="project.delivery_mode === 'integrated_feature'">标准客户端 · 工作区定制功能</span>
            <span>{{ project.current_version ? `当前 v${project.current_version}` : '运行模块未就绪' }}</span>
            <span class="private-mod-project__overall" :data-status="project.overall_status"> {{ project.overall_label }} </span>
          </div>
        </div>
        <div v-if="project.update_available" class="private-mod-project__update">
          <span>私有版本 v{{ project.latest_version }} 可更新</span>
          <button type="button" class="private-mod-center__update" :disabled="updating === project.mod_id" @click="updateProject(project)">
            {{ updating === project.mod_id ? '更新中…' : '更新私有 Mod' }}
          </button>
        </div>
        <span v-else-if="project.delivery_mode === 'integrated_feature'" class="private-mod-project__latest">随标准客户端更新，无需独立安装包</span>
        <span v-else-if="project.latest_version" class="private-mod-project__latest">已是最新私有版本</span>
      </header>

      <p v-if="project.description" class="private-mod-project__description">{{ project.description }}</p>

      <div
        class="private-mod-project__tracks"
        :class="{ 'private-mod-project__tracks--onboarding': nodesOf(project, 'employees').length > 0 }"
      >
        <section
          v-for="rail in trackRails"
          v-show="rail.id !== 'modules' || nodesOf(project, rail.id).length"
          :key="rail.id"
          class="private-mod-track"
          :class="`private-mod-track--${rail.id}`"
        >
          <template v-if="rail.id === 'employees'">
            <header class="onboard-track__header">
              <div>
                <span class="private-mod-track__kicker">交付轨道 02 · 员工入职</span>
                <h5>AI 员工入职</h5>
              </div>
              <div class="onboard-roster">
                <span class="onboard-roster__stack" aria-hidden="true">
                  <template v-for="node in nodesOf(project, 'employees')" :key="`roster-${node.id}`">
                    <img v-if="avatarSrc(node)" :src="avatarSrc(node)" :alt="node.label" />
                  </template>
                </span>
                <span class="onboard-roster__text">
                  {{ nodesOf(project, 'employees').length }} 位员工 · {{ deliveredEmployees(project) }} 位已上岗
                </span>
              </div>
            </header>
            <p class="onboard-track__lead">
              从入职准备、试岗培训到转正验收，让每一位 AI 员工都带着工牌和档案正式上岗。
            </p>

            <ol v-if="nodesOf(project, 'employees').length" class="onboard-roster-list" aria-label="AI 员工入职档案">
              <li
                v-for="(node, index) in nodesOf(project, 'employees')"
                :key="node.id"
                class="onboard-card"
                :data-status="node.status"
              >
                <span class="onboard-card__glow" aria-hidden="true"></span>
                <div class="onboard-card__hero">
                  <div class="onboard-avatar" :data-status="node.status">
                    <img
                      v-if="avatarSrc(node)"
                      :src="avatarSrc(node)"
                      :alt="`${node.label} 头像`"
                      @error="markAvatarBroken(node.id)"
                    />
                    <span v-else class="onboard-avatar__fallback">{{ employeeInitial(node.label) }}</span>
                    <span class="onboard-avatar__badge" aria-hidden="true">
                      <svg v-if="node.status === 'delivered'" viewBox="0 0 16 16">
                        <path d="M3.5 8.5l3 3 6-6" />
                      </svg>
                      <template v-else>{{ String(index + 1).padStart(2, '0') }}</template>
                    </span>
                  </div>

                  <div class="onboard-identity">
                    <div class="onboard-identity__title">
                      <h6>{{ node.label }}</h6>
                      <span class="onboard-status" :data-status="node.status">
                        {{ onboardingStatusLabel(node.status) }}
                      </span>
                    </div>
                    <div class="onboard-meta">
                      <span>岗位 · {{ project.name || node.label }}</span>
                      <span>员工编号 · {{ node.id }}</span>
                      <span v-if="project.current_version">版本 · v{{ project.current_version }}</span>
                    </div>
                    <p v-if="node.summary" class="onboard-identity__summary">{{ node.summary }}</p>
                  </div>

                  <div v-if="node.status === 'delivered'" class="onboard-stamp" aria-label="已正式上岗">
                    <span>已上岗</span>
                    <small>ONBOARD</small>
                  </div>
                </div>

                <div class="onboard-steps" aria-label="员工入职进度">
                  <div
                    v-for="step in onboardingSteps"
                    :key="step.id"
                    class="onboard-step"
                    :data-state="onboardingStepState(node, step.id)"
                  >
                    <div class="onboard-step__track">
                      <span class="onboard-step__dot">
                        <svg
                          v-if="onboardingStepState(node, step.id) === 'done'"
                          viewBox="0 0 16 16"
                          aria-hidden="true"
                        >
                          <path d="M3.5 8.5l3 3 6-6" />
                        </svg>
                        <template v-else>{{ step.index }}</template>
                      </span>
                      <span class="onboard-step__line" aria-hidden="true"></span>
                    </div>
                    <strong>{{ step.title }}</strong>
                    <small>{{ onboardingStepHint(node, step) }}</small>
                  </div>
                </div>

                <div class="onboard-card__footer">
                  <div class="onboard-card__note">
                    <span class="onboard-card__note-label">
                      {{ node.status === 'delivered' ? '入职状态' : '下一步' }}
                    </span>
                    <span>
                      {{
                        node.status === 'delivered'
                          ? '已完成转正验收，正式独立上岗'
                          : node.goal || stageGoal(node.status) || '按入职流程推进到下一阶段'
                      }}
                    </span>
                  </div>
                  <div class="onboard-card__actions">
                    <button
                      v-for="next in node.next_stages || []"
                      :key="`${node.id}-${next}`"
                      type="button"
                      class="private-mod-node__action onboard-action"
                      :class="{ 'private-mod-node__action--rework': next === 'rework' }"
                      :disabled="savingStatus === `${project.mod_id}:${rail.id}:${node.id}`"
                      @click="onAdvanceClick(project, rail.id, node, next)"
                    >
                      {{ onboardingActionLabel(node.status, next) }}
                    </button>
                    <span v-if="!(node.next_stages || []).length" class="onboard-hired">
                      <svg viewBox="0 0 16 16" aria-hidden="true">
                        <path d="M3.5 8.5l3 3 6-6" />
                      </svg>
                      已正式上岗
                    </span>
                    <button
                      v-if="(node.timeline || []).length"
                      type="button"
                      class="onboard-record-toggle"
                      :aria-expanded="expandedTimeline === node.id"
                      @click="toggleTimeline(node.id)"
                    >
                      {{ expandedTimeline === node.id ? '收起入职记录' : '查看入职记录' }}
                      <span>{{ (node.timeline || []).length }}</span>
                    </button>
                  </div>
                </div>

                <p v-if="node.status === 'rework' && lastReworkNote(node)" class="onboard-rework-note">
                  {{ lastReworkNote(node) }}
                </p>

                <div v-if="expandedTimeline === node.id" class="onboard-timeline">
                  <div
                    v-for="(event, eventIndex) in node.timeline || []"
                    :key="`${node.id}-event-${eventIndex}`"
                    class="onboard-timeline__row"
                  >
                    <span class="onboard-timeline__dot" :data-status="event.status" aria-hidden="true"></span>
                    <div class="onboard-timeline__body">
                      <div>
                        <strong>{{ onboardingStatusLabel(event.status) }}</strong>
                        <time>{{ formatEventTime(event.at) }}</time>
                      </div>
                      <p v-if="event.note">{{ event.note }}</p>
                    </div>
                  </div>
                </div>
              </li>
            </ol>
            <div v-else class="private-mod-track__empty">{{ rail.empty }}</div>
          </template>

          <template v-else>
            <header class="private-mod-track__header">
              <div>
                <span class="private-mod-track__kicker">{{ rail.kicker }}</span>
                <h5>{{ rail.label }}</h5>
              </div>
              <span class="private-mod-track__rollup" :data-status="trackStatus(project, rail.id)">
                {{ stageLabel(project, rail.id, trackStatus(project, rail.id)) }}
              </span>
            </header>
            <p class="private-mod-track__summary">{{ rail.summary }}</p>

            <ol class="private-mod-flow" aria-label="主流程阶段">
              <li
                v-for="(step, stepIndex) in happyPath"
                :key="step"
                class="private-mod-flow__step"
                :data-done="flowStepDone(project, rail.id, step)"
              >
                <span class="private-mod-flow__num">{{ String(stepIndex + 1).padStart(2, '0') }}</span>
                <span class="private-mod-flow__name">{{ stageLabel(project, rail.id, step) }}</span>
                <small>{{ stageGoal(step) }}</small>
              </li>
            </ol>

            <ol v-if="nodesOf(project, rail.id).length" class="private-mod-rail" :aria-label="`${rail.label}节点`">
              <li v-for="(node, index) in nodesOf(project, rail.id)" :key="node.id" class="private-mod-node" :data-status="node.status">
                <div class="private-mod-node__top">
                  <div class="private-mod-node__index" aria-hidden="true">{{ String(index + 1).padStart(2, '0') }}</div>
                  <div class="private-mod-node__body">
                    <div class="private-mod-node__title">{{ node.label }}</div>
                    <small v-if="node.summary">{{ node.summary }}</small>
                  </div>
                  <span class="private-mod-node__badge">{{ node.status_label || stageLabel(project, rail.id, node.status) }}</span>
                </div>

                <div class="private-mod-node__pipeline" aria-hidden="true">
                  <span
                    v-for="step in happyPath"
                    :key="`${node.id}-${step}`"
                    class="private-mod-node__pip"
                    :data-active="pipelineActive(node, step)"
                    :data-done="pipelineDone(node, step)"
                    :data-rework="node.status === 'rework'"
                    >{{ stageLabel(project, rail.id, step) }}</span
                  >
                </div>

                <p class="private-mod-node__goal">目标：{{ node.goal || stageGoal(node.status) || '按流程推进到下一阶段' }}</p>

                <div class="private-mod-node__actions">
                  <button
                    v-for="next in node.next_stages || []"
                    :key="`${node.id}-${next}`"
                    type="button"
                    class="private-mod-node__action"
                    :class="{ 'private-mod-node__action--rework': next === 'rework' }"
                    :disabled="savingStatus === `${project.mod_id}:${rail.id}:${node.id}`"
                    @click="onAdvanceClick(project, rail.id, node, next)"
                  >
                    {{ nextActionLabel(project, rail.id, node.status, next) }}
                  </button>
                  <span v-if="!(node.next_stages || []).length" class="private-mod-node__done">流程已结束</span>
                </div>
                <p v-if="node.status === 'rework' && lastReworkNote(node)" class="private-mod-node__ticket">{{ lastReworkNote(node) }}</p>
              </li>
            </ol>
            <div v-else class="private-mod-track__empty">{{ rail.empty }}</div>
          </template>
        </section>
      </div>
    </article>
  </div>

  <div
    v-if="reworkDialog.open"
    class="private-mod-rework-mask"
    role="dialog"
    aria-modal="true"
    aria-label="填写返工问题"
    @click.self="closeReworkDialog"
  >
    <form class="private-mod-rework" @submit.prevent="submitRework">
      <header>
        <h4>转返工 · 填写问题</h4>
        <p>问题会开成客服变更工单（bug_fix），不另建工单系统。</p>
      </header>
      <div class="private-mod-rework__meta">
        <span>{{ reworkDialog.projectName }}</span>
        <code>{{ reworkDialog.nodeLabel }}</code>
      </div>
      <label class="private-mod-rework__label" for="private-mod-rework-problem">问题说明</label>
      <textarea
        id="private-mod-rework-problem"
        v-model="reworkDialog.problem"
        rows="5"
        maxlength="2000"
        placeholder="例如：考勤表转化后部门列错位，样例文件已附……"
        required
      />
      <footer class="private-mod-rework__footer">
        <button type="button" class="private-mod-rework__cancel" @click="closeReworkDialog">取消</button>
        <button type="submit" class="private-mod-node__action private-mod-node__action--rework" :disabled="!!savingStatus">
          {{ savingStatus ? '提交中…' : '开单并转返工' }}
        </button>
      </footer>
    </form>
  </div>
</section>

</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { apiFetch } from '@/utils/apiBase'
import { employeeAvatarUrl } from '@/utils/employeeAvatar'
import { useAccountProfileStore } from '@/stores/accountProfile'
import PrivateRecordingMaterialPanel from './PrivateRecordingMaterialPanel.vue'
import PrivateDesktopQuotePanel from './PrivateDesktopQuotePanel.vue'

const account = useAccountProfileStore()
let deliveryGeneration = 0
let accountGeneration = 0
let deliveryAbort = null

const projects = ref([])
const versionedMain = ref(false)
const versionedMainAvailable = computed(() =>
  projects.value.some((row) => row?.runtime_mod_id === 'sunbird-attendance-custom'),
)
const requests = ref([])
const solutionError = ref('')
const pendingSolutions = ref([])
const linkedPlans = computed(() => pendingSolutions.value.map(plan => ({
  ...plan,
  ticket: requests.value.filter(item => customOf(item).landing_contact_id === plan.landing_contact_id)
    .sort((a, b) => b.id - a.id)[0],
})))
function preparePlan(plan) {
  versionedMain.value = false
  requestForm.value = {
    open: true, kind: 'bundle', landingContactId: plan.landing_contact_id,
    title: '企业方案 · ' + plan.order, suggestedId: '',
    requirements: [plan.scope, ...plan.items].join('\n'),
    acceptanceCriteria: plan.acceptance || '',
  }
}
const happyPath = ref(['production', 'testing', 'acceptance', 'delivered'])
const stageFlow = ref({})
const defaultStageLabels = {
  production: '制作中',
  testing: '测试中',
  rework: '返工中',
  acceptance: '验收中',
  delivered: '已交付',
  partial: '部分完成',
}
const defaultGoals = {
  production: '完成开发与自测，进入可测状态',
  testing: '用例通过；不通过则返工',
  rework: '修复问题后重回测试',
  acceptance: '生产/客户验收通过后交付',
  delivered: '节点交付完成，流程结束',
}
const trackRails = [
  {
    id: 'modules',
    kicker: '交付轨道 01 · 模块',
    label: '业务模块',
    summary: '每个模块节点走完整交付流程（例：太阳鸟「考勤表转化」）。',
    empty: '当前定制包未声明模块节点。',
  },
  {
    id: 'employees',
    kicker: '交付轨道 02 · 员工',
    label: 'AI 员工',
    summary: '每个员工节点独立走制作 / 测试 / 验收 / 上岗流程。',
    empty: '当前定制包未声明员工节点。',
  },
]
const loading = ref(false)
const updating = ref('')
const savingStatus = ref('')
const error = ref('')
const remoteError = ref('')
const requestError = ref('')
const submittingRequest = ref(false)
const requestBusy = ref('')
const reworkRequestId = ref(0)
const requestReworkNotes = ref({})
const requestMainSource = ref({})
const requestKinds = [
  { id: 'module', label: '业务模块', summary: '生成可安装的私有 Mod 模块' },
  { id: 'employee', label: 'AI 员工', summary: '生成员工包、Skill 组和运行校验' },
  { id: 'bundle', label: 'Mod + 员工', summary: '交付模块与配套生产员工' },
]
const requestForm = ref({
  open: false,
  kind: 'bundle',
  title: '',
  suggestedId: '',
  requirements: '',
  acceptanceCriteria: '',
})
const reworkDialog = ref({
  open: false,
  project: null,
  track: '',
  nodeId: '',
  projectName: '',
  nodeLabel: '',
  problem: '',
})
const expandedTimeline = ref('')
const brokenAvatars = ref({})
const onboardingSteps = [
  { id: 'production', index: '01', title: '入职准备', hint: '建档 · 配发工牌' },
  { id: 'testing', index: '02', title: '试岗培训', hint: '业务样例试跑' },
  { id: 'acceptance', index: '03', title: '转正验收', hint: '主管验收确认' },
  { id: 'delivered', index: '04', title: '正式上岗', hint: '独立值守岗位' },
]
const onboardingStatusText = {
  production: '入职准备中',
  testing: '试岗中',
  rework: '暂缓入职',
  acceptance: '待验收转正',
  delivered: '已正式上岗',
  partial: '部分上岗',
}

function avatarSrc(node) {
  const id = String(node?.id || '').trim()
  if (!id || brokenAvatars.value[id]) return ''
  return employeeAvatarUrl(id) || ''
}

function markAvatarBroken(id) {
  brokenAvatars.value = { ...brokenAvatars.value, [String(id || '').trim()]: true }
}

function employeeInitial(label) {
  return String(label || '').trim().slice(0, 1) || '员'
}

function onboardingStatusLabel(status) {
  const key = String(status || '').trim()
  return onboardingStatusText[key] || defaultStageLabels[key] || key || '入职准备中'
}

function onboardingStepState(node, step) {
  const cur = String(node?.status || 'production')
  if (cur === 'rework') {
    if (step === 'production') return 'done'
    if (step === 'testing') return 'rework'
    return 'todo'
  }
  if (cur === 'delivered') return 'done'
  const curIdx = happyIndex(cur)
  const stepIdx = happyPath.value.indexOf(step)
  if (curIdx > stepIdx) return 'done'
  if (curIdx === stepIdx) return 'active'
  return 'todo'
}

function onboardingStepHint(node, step) {
  const state = onboardingStepState(node, step.id)
  if (state === 'rework') return '需整改后重新试岗'
  if (state === 'done') return '已完成'
  if (state === 'active') return `${step.hint}中`
  return step.hint
}

function onboardingActionLabel(current, next) {
  if (next === 'rework') return '退回整改'
  if (current === 'rework' && next === 'testing') return '整改完成，重新试岗'
  const labels = {
    testing: '开始试岗',
    acceptance: '提交转正验收',
    delivered: '确认正式上岗',
  }
  return labels[next] || `推进到${onboardingStatusLabel(next)}`
}

function deliveredEmployees(project) {
  return nodesOf(project, 'employees').filter((node) => node?.status === 'delivered').length
}

function toggleTimeline(nodeId) {
  const id = String(nodeId || '')
  expandedTimeline.value = expandedTimeline.value === id ? '' : id
}

function formatEventTime(raw) {
  if (!raw) return ''
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return String(raw)
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

function responseMessage(body, fallback) {
  return String(body?.detail || body?.message || body?.error || fallback).trim() || fallback
}

function customOf(item) {
  return item?.custom_delivery && typeof item.custom_delivery === 'object' ? item.custom_delivery : {}
}

function latestRun(item) {
  const runs = customOf(item).runs
  return Array.isArray(runs) && runs.length ? runs[runs.length - 1] : null
}

function kindLabel(kind) {
  return requestKinds.find((row) => row.id === kind)?.label || '客户定制'
}

function stepMessage(step) {
  const message = step?.message
  if (message && typeof message === 'object') return String(message.summary || '')
  return String(
    message ||
      {
        pending: '待执行',
        running: '执行中',
        done: '已通过',
        skipped: '不适用',
        error: '未通过',
      }[step?.status] ||
      '',
  )
}

async function submitCustomRequest() {
  const generation = accountGeneration
  const form = requestForm.value
  const title = String(form.title || '').trim()
  const requirements = String(form.requirements || '').trim()
  const acceptanceCriteria = String(form.acceptanceCriteria || '').trim()
  if (title.length < 2 || requirements.length < 8 || acceptanceCriteria.length < 4) {
    error.value = '请完整填写需求名称、需求说明和验收标准'
    return
  }
  submittingRequest.value = true
  error.value = ''
  try {
    const response = await apiFetch('/api/mod-store/private-delivery/requests', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        landing_contact_id: form.landingContactId,
        kind: versionedMain.value ? 'module' : form.kind,
        source_mode: versionedMain.value ? 'versioned_main' : 'generated',
        title,
        requirements,
        acceptance_criteria: acceptanceCriteria,
        suggested_id: versionedMain.value ? 'sunbird-attendance-custom' : String(form.suggestedId || '').trim() || undefined,
      }),
      timeoutMs: 60_000,
    })
    const body = await response.json().catch(() => ({}))
    if (generation !== accountGeneration) return
    if (!response.ok || body?.success !== true) {
      throw new Error(responseMessage(body, `定制需求受理失败（HTTP ${response.status}）`))
    }
    requestForm.value = {
      open: false,
      kind: 'bundle',
      title: '',
      suggestedId: '',
      requirements: '',
      acceptanceCriteria: '',
    }
    versionedMain.value = false
    await loadDelivery()
  } catch (cause) {
    if (generation === accountGeneration) error.value = cause instanceof Error ? cause.message : '定制需求受理失败'
  } finally {
    if (generation === accountGeneration) submittingRequest.value = false
  }
}

function toggleRequestRework(item) {
  reworkRequestId.value = reworkRequestId.value === item.id ? 0 : item.id
}

async function decideRequest(item, action) {
  const generation = accountGeneration
  const note = String(requestReworkNotes.value[item.id] || '').trim()
  if (action === 'rework' && note.length < 4) {
    error.value = '返工意见至少 4 个字'
    return
  }
  requestBusy.value = `${action}:${item.id}`
  error.value = ''
  try {
    const response = await apiFetch(`/api/mod-store/private-delivery/requests/${item.id}/decision`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action, note: note || undefined, source_mode: action === 'rework' && requestMainSource.value[item.id] ? 'versioned_main' : undefined }),
      timeoutMs: 60_000,
    })
    const body = await response.json().catch(() => ({}))
    if (generation !== accountGeneration) return
    if (!response.ok || body?.success !== true) {
      throw new Error(responseMessage(body, `定制交付操作失败（HTTP ${response.status}）`))
    }
    reworkRequestId.value = 0
    delete requestReworkNotes.value[item.id]
    delete requestMainSource.value[item.id]
    await loadDelivery()
  } catch (cause) {
    if (generation === accountGeneration) error.value = cause instanceof Error ? cause.message : '定制交付操作失败'
  } finally {
    if (generation === accountGeneration) requestBusy.value = ''
  }
}

async function installRequestArtifact(item, artifact) {
  const generation = accountGeneration
  if (!artifact?.kind) return
  requestBusy.value = `install:${item.id}:${artifact.kind}:${artifact.id}`
  error.value = ''
  try {
    const response = await apiFetch(`/api/mod-store/private-delivery/requests/${item.id}/install`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ artifact_kind: artifact.kind, artifact_id: artifact.id }),
      timeoutMs: 180_000,
    })
    const body = await response.json().catch(() => ({}))
    if (generation !== accountGeneration) return
    if (!response.ok || body?.success !== true) {
      throw new Error(responseMessage(body, `定制产物安装失败（HTTP ${response.status}）`))
    }
    await loadDelivery()
  } catch (cause) {
    if (generation === accountGeneration) error.value = cause instanceof Error ? cause.message : '定制产物安装失败'
  } finally {
    if (generation === accountGeneration) requestBusy.value = ''
  }
}

function lastReworkNote(node) {
  const timeline = Array.isArray(node?.timeline) ? node.timeline : []
  for (let i = timeline.length - 1; i >= 0; i -= 1) {
    const row = timeline[i]
    if (row && row.status === 'rework' && row.note) return String(row.note)
  }
  return ''
}

function onAdvanceClick(project, track, node, status) {
  if (status === 'rework') {
    reworkDialog.value = {
      open: true,
      project,
      track,
      nodeId: node.id,
      projectName: project.name || project.mod_id,
      nodeLabel: node.label || node.id,
      problem: '',
    }
    return
  }
  advanceNode(project, track, node.id, status)
}

function closeReworkDialog() {
  reworkDialog.value = {
    open: false,
    project: null,
    track: '',
    nodeId: '',
    projectName: '',
    nodeLabel: '',
    problem: '',
  }
}

async function submitRework() {
  const dlg = reworkDialog.value
  const problem = String(dlg.problem || '').trim()
  if (problem.length < 4) {
    error.value = '转返工须填写问题说明（至少 4 个字）'
    return
  }
  if (!dlg.project) return
  await advanceNode(dlg.project, dlg.track, dlg.nodeId, 'rework', problem)
  if (!error.value) closeReworkDialog()
}

function nodesOf(project, track) {
  const nodes = project?.track_nodes?.[track]
  return Array.isArray(nodes) ? nodes : []
}

function stageGoal(stage) {
  const fromApi = stageFlow.value?.[stage]?.goal
  return String(fromApi || defaultGoals[stage] || '').trim()
}

function happyIndex(status) {
  const idx = happyPath.value.indexOf(status === 'rework' ? 'testing' : status)
  return idx
}

function pipelineDone(node, step) {
  const cur = String(node?.status || 'production')
  if (cur === 'delivered') return true
  if (cur === 'rework') return happyIndex('production') >= happyPath.value.indexOf(step) && step === 'production'
  const curIdx = happyIndex(cur)
  const stepIdx = happyPath.value.indexOf(step)
  return curIdx > stepIdx
}

function pipelineActive(node, step) {
  const cur = String(node?.status || 'production')
  if (cur === 'rework') return step === 'testing'
  return cur === step
}

function flowStepDone(project, track, step) {
  const nodes = nodesOf(project, track)
  if (!nodes.length) return false
  return nodes.every(
    (node) => pipelineDone(node, step) || (pipelineActive(node, step) && ['acceptance', 'delivered'].includes(node.status)),
  )
}

function nextActionLabel(project, track, current, next) {
  const curLabel = stageLabel(project, track, current)
  const nextLabel = stageLabel(project, track, next)
  if (next === 'rework') return `转返工`
  if (current === 'rework' && next === 'testing') return `返工完成，重回测试`
  return `推进到${nextLabel}`
}

async function loadDelivery() {
  const generation = ++deliveryGeneration
  deliveryAbort?.abort()
  const controller = new AbortController()
  deliveryAbort = controller
  loading.value = true
  error.value = ''
  remoteError.value = ''
  requestError.value = ''
  try {
    const response = await apiFetch('/api/mod-store/private-delivery', { timeoutMs: 30_000, signal: controller.signal })
    const body = await response.json().catch(() => ({}))
    if (generation !== deliveryGeneration || controller.signal.aborted) return
    if (!response.ok || body?.success !== true) {
      throw new Error(responseMessage(body, `私有 Mod 状态读取失败（HTTP ${response.status}）`))
    }
    projects.value = (Array.isArray(body?.data?.projects) ? body.data.projects : []).filter((row) => {
      const mid = String(row?.mod_id || '').trim()
      if (!mid || mid.endsWith('-industry')) return false
      return true
    })
    pendingSolutions.value = body.data?.pending_solutions || []
    solutionError.value = body.data?.solution_error || ''
    requests.value = Array.isArray(body?.data?.requests) ? body.data.requests : []
    if (Array.isArray(body?.data?.happy_path) && body.data.happy_path.length) {
      happyPath.value = body.data.happy_path
    }
    if (body?.data?.stage_flow && typeof body.data.stage_flow === 'object') {
      stageFlow.value = body.data.stage_flow
    }
    remoteError.value = String(body?.data?.remote_error || '').trim()
    requestError.value = String(body?.data?.request_error || '').trim()
  } catch (cause) {
    if (generation === deliveryGeneration && !controller.signal.aborted) error.value = cause instanceof Error ? cause.message : '私有 Mod 状态读取失败'
  } finally {
    if (generation === deliveryGeneration) loading.value = false
  }
}

function trackStatus(project, track) {
  const canonical = track === 'business' ? 'modules' : track
  return String(project?.tracks?.[canonical]?.status || project?.tracks?.business?.status || 'production')
}

function stageLabel(project, track, stage) {
  const canonical = track === 'business' ? 'modules' : track
  const fromFlow = stageFlow.value?.[stage]?.label
  return String(
    fromFlow ||
      project?.stage_labels?.[canonical]?.[stage] ||
      project?.stage_labels?.business?.[stage] ||
      defaultStageLabels[stage] ||
      stage,
  )
}

async function advanceNode(project, track, nodeId, status, note = '') {
  const generation = accountGeneration
  if (!status || !nodeId) return
  const key = `${project.mod_id}:${track}:${nodeId}`
  savingStatus.value = key
  error.value = ''
  try {
    const response = await apiFetch('/api/mod-store/private-delivery/status', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        mod_id: project.mod_id,
        track,
        node_id: nodeId,
        status,
        note: note || undefined,
      }),
      timeoutMs: 30_000,
    })
    const body = await response.json().catch(() => ({}))
    if (generation !== accountGeneration) return
    if (!response.ok || body?.success !== true) {
      throw new Error(responseMessage(body, `流程推进失败（HTTP ${response.status}）`))
    }
    await loadDelivery()
  } catch (cause) {
    if (generation === accountGeneration) error.value = cause instanceof Error ? cause.message : '流程推进失败'
  } finally {
    if (generation === accountGeneration) savingStatus.value = ''
  }
}

async function updateProject(project) {
  const generation = accountGeneration
  if (!project?.mod_id || updating.value) return
  updating.value = project.mod_id
  error.value = ''
  try {
    const response = await apiFetch('/api/mod-store/private-mod/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        mod_id: project.mod_id,
        expected_version: project.latest_version || '',
      }),
      timeoutMs: 120_000,
    })
    const body = await response.json().catch(() => ({}))
    if (generation !== accountGeneration) return
    if (!response.ok || body?.success !== true) {
      throw new Error(responseMessage(body, `私有 Mod 更新失败（HTTP ${response.status}）`))
    }
    await loadDelivery()
  } catch (cause) {
    if (generation === accountGeneration) error.value = cause instanceof Error ? cause.message : '私有 Mod 更新失败'
  } finally {
    if (generation === accountGeneration) updating.value = ''
  }
}

let deliveryPollTimer = null
watch(() => [account.tenantId, account.marketUserId, account.localUserId, account.impersonatingMarketUserId], () => {
  deliveryGeneration++
  accountGeneration++
  deliveryAbort?.abort()
  projects.value = []
  versionedMain.value = false
  requests.value = []
  pendingSolutions.value = []
  solutionError.value = ''
  requestForm.value = { open: false, kind: 'bundle', title: '', suggestedId: '', requirements: '', acceptanceCriteria: '' }
  requestBusy.value = updating.value = savingStatus.value = ''
  submittingRequest.value = false
  loading.value = false
  requestReworkNotes.value = {}
  requestMainSource.value = {}
  reworkRequestId.value = 0
  expandedTimeline.value = ''
  brokenAvatars.value = {}
  closeReworkDialog()
  error.value = remoteError.value = requestError.value = ''
  if (account.marketUserId !== null) void loadDelivery()
})
onMounted(() => {
  loadDelivery()
  deliveryPollTimer = window.setInterval(() => {
    if (!loading.value && !submittingRequest.value && !requestBusy.value) loadDelivery()
  }, 15_000)
})
onBeforeUnmount(() => {
  deliveryGeneration++
  accountGeneration++
  deliveryAbort?.abort()
  if (deliveryPollTimer) window.clearInterval(deliveryPollTimer)
})
</script>

<style scoped src="./PrivateModDeliveryPanel.css"></style>
