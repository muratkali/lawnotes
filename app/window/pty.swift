import Foundation

// MARK: - 3. The editor on a pseudo-terminal

enum PTYEvent: Sendable {
    case output(Data)
    case exited(Int32)
}

struct PTYError: Error, CustomStringConvertible {
    var description: String
}

private final class PTYProcessGuard: @unchecked Sendable {
    let pid: pid_t
    private let lock = NSLock()
    private var alive = true

    init(pid: pid_t) { self.pid = pid }

    func markDead() {
        lock.lock()
        alive = false
        lock.unlock()
    }

    func sendSignal(_ sig: Int32) {
        lock.lock()
        let ok = alive
        if ok { kill(pid, sig) }
        lock.unlock()
    }
}

@MainActor
final class PTYSession {
    let events: AsyncStream<PTYEvent>
    private let master: Int32
    private let guardProc: PTYProcessGuard
    private let writes = DispatchQueue(label: "lawnotes.pty.write")

    private init(master: Int32, pid: pid_t, guardProc: PTYProcessGuard, events: AsyncStream<PTYEvent>) {
        self.master = master
        self.guardProc = guardProc
        self.events = events
    }

    private static func find(_ program: String) -> String? {
        if program.contains("/") { return access(program, X_OK) == 0 ? program : nil }
        let path = ProcessInfo.processInfo.environment["PATH"] ?? "/usr/bin:/bin"
        for dir in path.split(separator: ":") {
            let candidate = "\(dir)/\(program)"
            if access(candidate, X_OK) == 0 { return candidate }
        }
        return nil
    }

    static func start(program: String, arguments: [String], cols: Int, rows: Int,
                      environment: [String: String]? = nil) throws -> PTYSession {
        guard let path = find(program) else { throw PTYError(description: "cannot find \(program)") }
        var env = environment ?? ProcessInfo.processInfo.environment
        env["TERM"] = "xterm-256color"
        env["TERM_PROGRAM"] = "LawNotesWindow"
        env["COLORTERM"] = nil
        // A window opened from the Finder has no locale; the editor and curses need UTF-8.
        let locale = (env["LC_ALL"] ?? env["LC_CTYPE"] ?? env["LANG"] ?? "").uppercased()
        if !locale.contains("UTF-8") && !locale.contains("UTF8") {
            env["LANG"] = "en_GB.UTF-8"
            env["LC_ALL"] = nil
            env["LC_CTYPE"] = nil
        }
        // Everything the child needs is built before the fork: afterwards only execve is safe.
        let cPath = strdup(path)
        let argv: [UnsafeMutablePointer<CChar>?] = ([program] + arguments).map { strdup($0) } + [nil]
        let envp: [UnsafeMutablePointer<CChar>?] = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
        var size = winsize(ws_row: UInt16(rows), ws_col: UInt16(cols), ws_xpixel: 0, ws_ypixel: 0)
        var master: Int32 = -1
        let pid = forkpty(&master, nil, nil, &size)
        if pid < 0 { throw PTYError(description: "forkpty failed: \(String(cString: strerror(errno)))") }
        if pid == 0 {
            signal(SIGPIPE, SIG_DFL)
            var none = sigset_t()
            sigemptyset(&none)
            sigprocmask(SIG_SETMASK, &none, nil)
            for fd in Int32(3)..<256 { close(fd) }
            execve(cPath, argv, envp)
            _exit(127)
        }
        var t = termios()
        if tcgetattr(master, &t) == 0 { t.c_iflag |= tcflag_t(IUTF8); tcsetattr(master, TCSANOW, &t) }

        let (stream, continuation) = AsyncStream<PTYEvent>.makeStream()
        let fd = master
        let procGuard = PTYProcessGuard(pid: pid)
        DispatchQueue.global(qos: .userInteractive).async {
            var buffer = [UInt8](repeating: 0, count: 65536)
            while true {
                let n = read(fd, &buffer, buffer.count)
                if n > 0 { continuation.yield(.output(Data(buffer[0..<n]))) } else if n < 0 && errno == EINTR { continue } else { break }
            }
        }
        DispatchQueue.global(qos: .userInitiated).async {
            var info = siginfo_t()
            while Darwin.waitid(P_PID, id_t(pid), &info, WEXITED | WNOWAIT) < 0 && errno == EINTR {}
            procGuard.markDead()
            var status: Int32 = 0
            while waitpid(pid, &status, 0) < 0 && errno == EINTR {}
            usleep(150_000)   // let the last output be read first
            continuation.yield(.exited(status))
            continuation.finish()
        }
        return PTYSession(master: master, pid: pid, guardProc: procGuard, events: stream)
    }

    func send(_ bytes: [UInt8]) {
        guard !bytes.isEmpty else { return }
        let fd = master
        writes.async {
            var offset = 0
            while offset < bytes.count {
                let n = bytes.withUnsafeBytes { Darwin.write(fd, $0.baseAddress! + offset, bytes.count - offset) }
                if n > 0 { offset += n } else if n < 0 && (errno == EINTR || errno == EAGAIN) { continue } else { break }
            }
        }
    }

    func afterWrites(_ block: @escaping @Sendable () -> Void) {
        writes.async(execute: block)
    }

    func sendAfter(_ prep: @escaping @Sendable () -> [UInt8]?) {
        let fd = master
        writes.async {
            guard let bytes = prep(), !bytes.isEmpty else { return }
            var offset = 0
            while offset < bytes.count {
                let n = bytes.withUnsafeBytes { Darwin.write(fd, $0.baseAddress! + offset, bytes.count - offset) }
                if n > 0 { offset += n } else if n < 0 && (errno == EINTR || errno == EAGAIN) { continue } else { break }
            }
        }
    }

    func signalAfterWrites(_ sig: Int32, when predicate: @escaping @Sendable () -> Bool) {
        let proc = guardProc
        writes.async {
            if predicate() { proc.sendSignal(sig) }
        }
    }

    func resize(cols: Int, rows: Int) {
        var size = winsize(ws_row: UInt16(rows), ws_col: UInt16(cols), ws_xpixel: 0, ws_ypixel: 0)
        _ = ioctl(master, UInt(TIOCSWINSZ), &size)   // the kernel sends the editor SIGWINCH
    }

    /// What closing a terminal does: the editor saves the note and exits on SIGHUP.
    func hangUp() { guardProc.sendSignal(SIGHUP) }
    func kill9() { guardProc.sendSignal(SIGKILL) }
    func sendSignal(_ sig: Int32) { guardProc.sendSignal(sig) }
}

