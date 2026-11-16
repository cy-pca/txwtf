function txwtf.core.obj_inc(key_list, value, mod_time)
   -- given a key list, increments the value stored there by the
   -- value argument to this function.

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      -- if it doesn't exist, just set the value as if
      -- the original was zero.
      txwtf.core.obj_set(key_list, value, mod_time)
      return value
   end

   return redis.call("hincrbyfloat", obj_id, "value", value)
end


function txwtf.core.obj_inc_int(key_list, value, mod_time)
   -- given a key list, increments the value stored there by the
   -- integer value argument to this function.

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      -- if it doesn't exist, just set the value as if
      -- the original was zero.
      txwtf.core.obj_set(key_list, value, mod_time)
      return value
   end

   return redis.call("hincrby", obj_id, "value", value)
end
