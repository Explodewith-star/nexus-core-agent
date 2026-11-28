import hudson.plugins.git.GitSCM
import hudson.triggers.SCMTrigger
import jenkins.model.Jenkins
import org.jenkinsci.plugins.workflow.cps.CpsScmFlowDefinition
import org.jenkinsci.plugins.workflow.job.WorkflowJob

// Select a maintainer-controlled branch. Public PR code requires a disposable agent.
def branch = System.getenv('NEXUS_CI_BRANCH') ?: 'main'
if (!(branch in ['ci/nexus-delivery', 'main'])) throw new IllegalArgumentException('Invalid CI branch')
def jenkins = Jenkins.get()
def name = 'nexus-platform-' + branch.tokenize('/').last()
if (jenkins.getItem(name) == null) {
    def scm = new GitSCM(
        GitSCM.createRepoList('https://gitee.com/Leonx_niu/nexus-core-agent.git', null),
        [new hudson.plugins.git.BranchSpec('*/' + branch)], false, [], null, null, [])
    def job = jenkins.createProject(WorkflowJob, name)
    job.definition = new CpsScmFlowDefinition(scm, 'Jenkinsfile')
    job.addTrigger(new SCMTrigger('H/5 * * * *'))
    job.save()
}
