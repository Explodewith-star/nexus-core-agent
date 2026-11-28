import hudson.model.Node
import hudson.slaves.DumbSlave
import hudson.slaves.JNLPLauncher
import hudson.slaves.RetentionStrategy
import jenkins.model.Jenkins

// Provision one exclusive inbound agent. Authentication uses its Jenkins-issued node secret.
def controller = Jenkins.get()
if (controller.getNode('nexus-linux') == null) {
    def agent = new DumbSlave('nexus-linux', '/var/lib/nexus-ci-runner/work', new JNLPLauncher(true))
    agent.setNumExecutors(1)
    agent.setMode(Node.Mode.EXCLUSIVE)
    agent.setLabelString('nexus-linux')
    agent.setRetentionStrategy(RetentionStrategy.INSTANCE)
    controller.addNode(agent)
}
def secret = new File(controller.rootDir, 'secrets/nexus-linux-agent')
secret.createNewFile()
java.nio.file.Files.setPosixFilePermissions(secret.toPath(), java.nio.file.attribute.PosixFilePermissions.fromString('rw-------'))
secret.text = controller.getComputer('nexus-linux').getJnlpMac()
