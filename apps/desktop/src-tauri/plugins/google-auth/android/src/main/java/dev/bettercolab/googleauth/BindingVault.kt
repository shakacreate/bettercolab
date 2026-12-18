package dev.bettercolab.googleauth

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.AtomicFile
import java.io.File
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** No access/refresh tokens are persisted by this plugin. The native
 * backend can persist its verified account binding, encrypted with an
 * app-specific non-exportable key and excluded from backups. */
internal class BindingVault(context: Context) {
    private val record = AtomicFile(File(context.noBackupFilesDir, "colab-account-binding.v1"))
    private val alias = "dev.bettercolab.google-binding-v1"
    private fun store() = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

    private fun key(create: Boolean): SecretKey {
        val ks = store()
        (ks.getKey(alias, null) as? SecretKey)?.let { return it }
        check(create) { "Binding key unavailable" }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256).build())
        return generator.generateKey()
    }

    @Synchronized fun write(value: String) {
        val bytes = value.toByteArray(Charsets.UTF_8)
        try {
            require(bytes.size in 1..16384)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, key(true))
            val iv = cipher.iv
            require(iv.size == 12)
            val data = cipher.doFinal(bytes)
            val stream = record.startWrite()
            try {
                stream.write(iv)
                stream.write(data)
                record.finishWrite(stream)
            } catch (e: Exception) {
                record.failWrite(stream)
                throw e
            }
        } finally { bytes.fill(0) }
    }

    @Synchronized fun read(): String? {
        val input = try { record.openRead() } catch (_: java.io.FileNotFoundException) { return null }
        val data = input.use {
            require(it.channel.size() in 29L..16412L)
            it.readBytes()
        }
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key(false), GCMParameterSpec(128, data, 0, 12))
        val plain = cipher.doFinal(data, 12, data.size - 12)
        return try { plain.toString(Charsets.UTF_8) } finally { plain.fill(0) }
    }

    @Synchronized fun clear() {
        record.delete()
        val ks = store()
        if (ks.containsAlias(alias)) ks.deleteEntry(alias)
        check(!record.baseFile.exists())
    }
}
