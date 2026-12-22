package com.cloimism.stackpad;

import static org.junit.Assert.*;

import java.net.URI;
import org.junit.Test;

public class MainActivityTest {
    @Test
    public void usesDifferentWebPort_recognizesPadOnThePairedHost() {
        URI appUrl = URI.create("https://pc.example.com:48731");
        assertTrue(MainActivity.usesDifferentWebPort(appUrl, "https://PC.example.com:47189/"));
        assertTrue(MainActivity.usesDifferentWebPort(appUrl, "https://pc.example.com/"));
        assertFalse(MainActivity.usesDifferentWebPort(appUrl, "https://pc.example.com:48731/settings"));
        assertFalse(MainActivity.usesDifferentWebPort(appUrl, "https://other.example.com:47189/"));
        assertFalse(MainActivity.usesDifferentWebPort(appUrl, "http://pc.example.com:47189/"));
    }

    @Test
    public void usesDifferentWebPort_treatsImplicitAndExplicitDefaultsAsEqual() {
        assertFalse(MainActivity.usesDifferentWebPort(URI.create("https://pc.example.com"), "https://pc.example.com:443/"));
        assertFalse(MainActivity.usesDifferentWebPort(URI.create("http://pc.example.com:80"), "http://pc.example.com/"));
    }


    @Test
    public void buildSelectPadScript_acceptsValidPadIds() {
        String script = MainActivity.buildSelectPadScript("abc123_def-456");
        assertNotNull(script);
        assertTrue(script.contains("window.stackpadAlertPad = \"abc123_def-456\""));
        assertTrue(script.contains("detail: \"abc123_def-456\""));
    }

    @Test
    public void buildSelectPadScript_rejectsInjectionAndInvalidIds() {
        assertNull(MainActivity.buildSelectPadScript(null));
        assertNull(MainActivity.buildSelectPadScript(""));
        assertNull(MainActivity.buildSelectPadScript("x'}));document.title='INJECTED';//"));
        assertNull(MainActivity.buildSelectPadScript("../other"));
        assertNull(MainActivity.buildSelectPadScript("a".repeat(65)));
    }
}
