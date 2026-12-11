package io.github.azholdaspaev.nettyloomspring.example.jetty;

import org.eclipse.jetty.server.Connector;
import org.eclipse.jetty.server.ServerConnector;
import org.springframework.boot.jetty.ConfigurableJettyWebServerFactory;
import org.springframework.boot.web.server.WebServerFactoryCustomizer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * Gives Jetty the Netty target's default listen backlog, {@code server.netty.accept-count=128}.
 * Jetty's {@code ServerConnector} binds with an accept queue of 0, which the JDK turns into a
 * backlog of 50 ({@code ServerSocketChannel.bind}), and Boot 4.0.5 exposes no property for it.
 */
@Configuration
class BenchmarkJettyConfig {

    private static final int ACCEPT_QUEUE_SIZE = 128;

    @Bean
    WebServerFactoryCustomizer<ConfigurableJettyWebServerFactory> benchmarkAcceptQueueCustomizer() {
        return factory -> factory.addServerCustomizers(server -> {
            for (Connector connector : server.getConnectors()) {
                if (connector instanceof ServerConnector serverConnector) {
                    serverConnector.setAcceptQueueSize(ACCEPT_QUEUE_SIZE);
                }
            }
        });
    }
}
