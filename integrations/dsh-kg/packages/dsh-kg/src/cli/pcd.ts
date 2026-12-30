import { parseArgs } from 'node:util'
import { PCD_PARAMETERS, pcdInputError, type PcdRequest } from '../local/pcd.js'

export const PCD_USAGE = `  dsh-kg pcd --source-id <ID> [--identifier <完整编号>] [--fastener <牌号>] [--device <设备编号>]
  --group-by 默认 document（文件），row 查看工况明细，按参数去重可选 ${PCD_PARAMETERS.group_by.enum.slice(2).join('、')}。
  可重复 --source-id。其他条件包括 --drawing、--ref、--item、--revision、--revision-mode、--row-no、
  --layer-count、--entry、--entry-mm、--middle、--middle-mm、--exit、--exit-mm、--total-mm、--offset、--page-size。
`

/** Keep identifiers as strings. Never silently overwrite a repeated scalar filter. */
export function parsePcdArgs(argv: readonly string[]): PcdRequest {
  const options = Object.fromEntries(Object.keys(PCD_PARAMETERS).map(key => [
    key === 'source_ids' ? 'source-id' : key.replaceAll('_', '-'),
    { type: 'string' as const, multiple: key === 'source_ids' },
  ]))
  const { tokens } = parseArgs({ args: argv, options, tokens: true })
  const input: Record<string, string | string[] | number> = {}
  const sourceIds: string[] = []
  for (const token of tokens) {
    if (token.kind !== 'option' || token.value === undefined) throw new Error('参数无效。')
    if (token.name === 'source-id') {
      sourceIds.push(token.value)
      continue
    }
    const key = token.name.replaceAll('-', '_') as keyof typeof PCD_PARAMETERS
    if (Object.hasOwn(input, key)) throw new Error('同一工况条件不能多次指定。')
    if (PCD_PARAMETERS[key].type === 'integer') {
      if (!/^\d+$/u.test(token.value) || !Number.isSafeInteger(Number(token.value))) throw new Error('请输入有效的整数。')
      input[key] = Number(token.value)
    } else input[key] = token.value
  }
  const request = { ...input, source_ids: sourceIds }
  const error = pcdInputError(request)
  if (error) throw new Error(error)
  return request
}
