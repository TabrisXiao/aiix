

#ifndef LOADED_LOGGING
#define LOADED_LOGGING
#include <iostream>

class logger {
    public : 
    enum level{
        eDebug, eTrace
    };
    logger(level lv){
        log_level = lv; 
        }
    logger(logger& log){
        log_level = log.log_level;
        }

    static logger& start(level lv){
        static logger glogger = logger(lv);
        return glogger;
    }

    void log( const char* err, level lv){
        if(lv  >= log_level)
        std::cout<<"--log: "<<err<<std::endl;
    }
    void trace(const char* name, const char* err){
        std::string fname = name;
        std::string serr = err;
        serr = "[ "+fname+" ]: "+serr;
        log(serr.c_str(), eTrace);
    }
    void debug(const char* err){
        log(err, eDebug);
    }

    std::ostream & trace_ostream(const char * func_name) {
        std::cout.clear();
        // if the logging level is smaller than the `trace` level, suppress the logging output.
        if(log_level < eTrace ) std::cout.setstate(std::ios_base::badbit);
        std::string fname = func_name;
        fname = "[ "+fname+" ]: ";
        std::cout<<fname;
        return std::cout;
    }

    level log_level; 
};

#define log_trace(err) \
    glogger.trace(__func__, err)

#define runtimelog_trace() \
    glogger.trace_ostream(__func__)

auto glogger = logger::start(logger::eTrace);

#endif