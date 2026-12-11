"""Offline permissions-page scenario. All verification reads the delivered files."""

import json

from pm_orchestrator import models as m


FILES = {
    'architect': 'contracts/matrix.json', 'ui': 'ui/matrix-states.json',
    'backend': 'backend/matrix.json', 'frontend': 'frontend/matrix.json', 'docs': 'docs/permissions.md',
}
QUESTIONS = ['普通成员是否允许只读查看权限矩阵，还是仅管理员可访问？', '权限变更后是否需要同步更新接口文档与 CHANGELOG？']
DENIED = '权限不足，请联系管理员。'


def intake(pid, request):
    members = []
    for name in ('architect', 'ui', 'backend', 'frontend', 'security', 'qa', 'docs'):
        role = 'implementer' if name in ('backend', 'frontend') else name
        scope = [FILES[name]] if name in FILES else []
        if name == 'docs':
            scope.append('CHANGELOG.md')
        members.append(m.RoleAssignment(instance_id=name, role_id=role, rationale=f'{name} 负责权限设置页的交付与签核',
            write_scope=scope, review_focus=['AC1', 'AC2'],
            deliverable_owner_for=['AC1'] if name in FILES else []))
    return m.RequirementBrief(project_id=pid, user_request=request, summary=request, selected_members=members,
        open_questions=QUESTIONS, risk_signals=[m.RiskCategory.SHARED_CONTRACT, m.RiskCategory.SECURITY_AUTH],
        acceptance_criteria=[m.AcceptanceCriterion(id='AC1', description='页面与文档按接口契约呈现结果', verifiable_by='qa'),
                             m.AcceptanceCriterion(id='AC2', description='仅管理员可变更权限，越权操作返回 403', verifiable_by='security')])


def synthesize(brief, version, revision=''):
    notes = '\n'.join(brief.assumptions)
    member_read = '只读' in notes and not any(word in notes for word in ('仅管理员', '不允许', '不能', '不可'))
    examples = [
        m.ContractExample(name='管理员更新', kind='normal', request_or_input={'role': 'admin', 'action': 'update'}, expected_output={'status': 200}),
        m.ContractExample(name='成员查看', kind='normal' if member_read else 'error', request_or_input={'role': 'member', 'action': 'read'},
                          expected_output={'status': 200 if member_read else 403}),
        m.ContractExample(name='无效输入', kind='error', request_or_input={'role': 'admin', 'action': ''}, expected_output={'status': 400}),
    ]
    detail = '按矩阵契约实现设置页。'
    if version >= 2:
        examples.append(m.ContractExample(name='成员越权更新', kind='error', request_or_input={'role': 'member', 'action': 'update'},
                                          expected_output={'status': 403}))
        detail += f' 最小权限：仅管理员可以变更。无权限态禁用保存，错误反馈为「{DENIED}」'
    changelog = ('changelog' in notes.lower() or '同步更新' in notes) and not any(
        word in notes for word in ('不需要', '无需', '不用', '不更新'))
    contract = m.InterfaceContract(contract_id='matrix', title='权限矩阵', provider_instance_id='backend',
        consumer_instance_ids=['frontend'], spec_summary='权限操作及对应 HTTP 状态码', examples=examples)
    return m.UnifiedSpec(project_id=brief.project_id, version=version, status='reviewing', summary=brief.summary,
        contracts=[contract], acceptance_criteria=brief.acceptance_criteria,
        shared_file_owners={'CHANGELOG.md': 'docs'} if changelog else {},
        revision_reason=revision or ('补齐越权样例与界面状态' if version > 1 else ''),
        clauses=[m.SpecClause(clause_id='S1', title='权限矩阵交付约定', owner_instance_id='backend',
            required_reviewers=[a.instance_id for a in brief.selected_members], details='\n'.join(filter(None, [detail, notes])),
            related_criteria_ids=['AC1', 'AC2'])])


def execute(workspace, spec, order):
    name = order.instance_id
    contract = spec.contracts[0]
    matrix = {f"{e.request_or_input['role']}/{e.request_or_input['action']}": e.expected_output['status'] for e in contract.examples}
    states = {'403': DENIED, 'save_disabled_on_denial': True, 'spec_version': spec.version}
    if name in FILES:
        contents = {
            'architect': contract.model_dump_json(indent=2), 'backend': json.dumps(matrix),
            'ui': json.dumps(states, ensure_ascii=False), 'frontend': json.dumps(states, ensure_ascii=False),
            'docs': f'# 权限设置页\n\n{spec.clauses[0].details}\n\n接口版本 v{spec.version}。成员越权更新返回 403。\n{spec.revision_reason}\n',
        }
        path, text = FILES[name], contents[name]
        workspace.write_file(path, text, write_scope=order.write_scope, shared_file_owners=spec.shared_file_owners, instance_id=name)
        passed, command = workspace.read_file(path) == text, f'compare {path}'
        if name == 'docs' and spec.shared_file_owners.get('CHANGELOG.md') == name:
            entry = f'## v{spec.version}\n\n{spec.revision_reason or spec.summary}\n'
            previous = workspace.read_file('CHANGELOG.md') if 'CHANGELOG.md' in workspace.list_files() else ''
            if entry not in previous:
                workspace.write_file('CHANGELOG.md', entry + '\n' + previous, write_scope=order.write_scope,
                                     shared_file_owners=spec.shared_file_owners, instance_id=name)
            passed = passed and entry in workspace.read_file('CHANGELOG.md')
    elif order.role_id == 'security':
        policy = json.loads(workspace.read_file(FILES['backend']))
        passed = policy.get('member/update') == 403 and policy.get('admin/update') == 200 and policy == matrix
        command = '核对权限矩阵的读写边界和 403 样例'
    else:
        passed = (json.loads(workspace.read_file(FILES['frontend'])) == json.loads(workspace.read_file(FILES['ui'])) == states
                  and '403' in workspace.read_file(FILES['docs']) and json.loads(workspace.read_file(FILES['backend'])) == matrix)
        command = '核对页面、交互状态、文档及服务端样例'
    return m.CommandExecutionRecord(command=command, exit_code=int(not passed), stdout_excerpt='通过' if passed else '产物不匹配')
