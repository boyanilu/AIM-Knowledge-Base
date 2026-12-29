/** Profile-scoped command prefix that reaches the installed dsh-kg bin. */
export const KG_PROFILE_CLI = 'dsh plugin --profile web exec dsh-kg'

/** Default local KG discovery/setup command shown in recovery guidance. */
export const KG_SETUP_COMMAND = `${KG_PROFILE_CLI} setup`

/** Non-mutating connection diagnostic command shown in recovery guidance. */
export const KG_DOCTOR_COMMAND = `${KG_PROFILE_CLI} doctor`

/** Fresh edition databases require an active user before granting connector access. */
export const KG_EDITION_LOGIN = '当前版本尚未授权。请先在对应版本的知识库页面登录，再重试。'
